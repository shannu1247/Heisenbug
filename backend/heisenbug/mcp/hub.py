"""MCPHub: the MCP HOST. Owns one client session per server; decides what each role may do.

At start-up (ARCHITECTURE §4.2):  spawn/connect every server -> handshake -> tools/list ->
registry["codeintel.read_source"] = schema.  A server that cannot start is recorded as
unavailable; the investigation degrades honestly instead of crashing.

Every call goes through three checks, then the transport:
  1. allowlist     the role must be allowed this tool (config/permissions.yaml, deny by default)
  2. schema        the arguments must match the tool's JSON schema (validated HERE, before
                   anything is sent; host-only args such as `approved` may not be set by callers)
  3. approval      destructive / network calls need approved=True from the host
  4. transport     timeouts and broken connections -> reconnect with backoff (3x)

Every call (also refused ones) becomes an MCPCallRecord for tracing. Long strings in the
recorded arguments are shortened and secrets are masked.

Why one task per connection: anyio requires a client's context to be entered and exited in
the SAME task. LangGraph runs nodes in many tasks, so each connection gets an owner task that
opens it, and re-opens it on request (reconnect) or closes it at shutdown.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self, TextIO

import anyio
import jsonschema
import mcp_types
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import Implementation

from .policy import Policy

log = logging.getLogger(__name__)
CLIENT_INFO = Implementation(name="heisenbug", version="0.1.0")
PROTOCOL_ERRORS = {mcp_types.INVALID_PARAMS, mcp_types.METHOD_NOT_FOUND,
                   mcp_types.INVALID_REQUEST, mcp_types.PARSE_ERROR}
SECRET_KEYS = ("token", "secret", "password", "api_key", "apikey", "authorization")
MAX_RECORDED_STR = 200


# ---------------------------------------------------------------- data types

@dataclass
class ServerConfig:
    """One MCP server. `target` is what mcp.Client accepts: StdioServerParameters (subprocess
    over stdio), a URL string (Streamable HTTP) or an MCPServer object (in-process, tests)."""

    name: str
    target: Any
    bind_args: dict[str, Any] = field(default_factory=dict)  # injected, hidden from callers
    call_timeout_s: float = 120.0
    errlog: Path | None = None  # stdio servers: where their stderr goes


@dataclass
class RegisteredTool:
    qualname: str          # "codeintel.read_source"
    server: str
    name: str              # "read_source" (the server's own name)
    description: str
    input_schema: dict[str, Any]    # as the server published it
    visible_schema: dict[str, Any]  # what callers (and LLMs) see and are validated against
    read_only: bool | None = None
    destructive: bool | None = None


@dataclass
class CallResult:
    tool: str
    is_error: bool
    text: str
    data: dict[str, Any] | None = None


@dataclass
class MCPCallRecord:
    """One tool call, for tracing (Phase 16 stores these in `mcp_calls`)."""

    role: str
    server: str
    tool: str
    arguments: dict[str, Any]   # redacted
    outcome: str                # ok | tool_error | denied | invalid | needs_approval | transport
    duration_ms: int
    result_bytes: int = 0
    attempts: int = 0
    error: str | None = None


class HubError(Exception):
    kind = "hub_error"


class ToolNotFound(HubError):
    kind = "unknown_tool"


class PermissionDenied(HubError):
    kind = "denied"


class InvalidArguments(HubError):
    kind = "invalid"


class ApprovalRequired(HubError):
    kind = "needs_approval"


class TransportError(HubError):
    kind = "transport"


# ---------------------------------------------------------------- one connection

class _Connection:
    def __init__(self, cfg: ServerConfig, *, max_connect_attempts: int, backoff_s: float) -> None:
        self.cfg = cfg
        self.client: Client | None = None
        self.tools: list[Any] = []
        self.generation = 0
        self.error: str | None = None
        self.gave_up = False
        self._max_attempts = max_connect_attempts
        self._backoff = backoff_s
        self._wake = anyio.Event()
        self._changed = anyio.Event()
        self._stopping = False
        self._errlog: TextIO | None = None

    def _notify(self) -> None:
        self._changed.set()
        self._changed = anyio.Event()

    def _client(self) -> Client:
        target = self.cfg.target
        if isinstance(target, StdioServerParameters) and self.cfg.errlog is not None:
            if self._errlog is None:
                self.cfg.errlog.parent.mkdir(parents=True, exist_ok=True)
                self._errlog = open(self.cfg.errlog, "a", encoding="utf-8")  # noqa: SIM115
            target = stdio_client(target, errlog=self._errlog)
        return Client(target, client_info=CLIENT_INFO, mode="auto")

    async def run(self) -> None:
        """Owner task: open the session, keep it until asked to restart/stop, repeat."""
        attempt = 0
        try:
            while not self._stopping:
                try:
                    async with self._client() as c:
                        self.tools = await _list_all_tools(c)
                        self.client, self.error, self.gave_up = c, None, False
                        self.generation += 1
                        attempt = 0
                        self._notify()
                        await self._wake.wait()
                except anyio.get_cancelled_exc_class():
                    raise
                except Exception as e:  # noqa: BLE001 - any failure: record it, maybe retry
                    self.error = _short(e)
                    log.warning("MCP server %s: %s", self.cfg.name, self.error)
                self.client = None
                self._wake = anyio.Event()
                self._notify()
                if self._stopping:
                    break
                attempt += 1
                if attempt >= self._max_attempts:
                    self.gave_up = True  # stop hammering it; a call may ask again later
                    self._notify()
                    await self._wake.wait()
                    self._wake = anyio.Event()
                    attempt, self.gave_up = 0, False
                else:
                    await anyio.sleep(self._backoff * 2 ** (attempt - 1))
        finally:
            if self._errlog is not None:
                self._errlog.close()

    async def wait_ready(self, timeout_s: float) -> Client | None:
        with anyio.move_on_after(timeout_s):
            while self.client is None and not self.gave_up:
                changed = self._changed
                await changed.wait()
        return self.client

    def restart(self, seen_generation: int) -> None:
        """Ask the owner task to reconnect (only if nobody else did since we saw the failure)."""
        if self.gave_up or (self.client is not None and self.generation == seen_generation):
            self._wake.set()  # (while client is None the owner task is already reconnecting)

    def stop(self) -> None:
        self._stopping = True
        self._wake.set()


async def _list_all_tools(c: Client) -> list[Any]:
    tools, cursor = [], None
    while True:
        page = await c.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            return tools


# ---------------------------------------------------------------- the hub

class MCPHub:
    def __init__(self, servers: list[ServerConfig], policy: Policy | None = None, *,
                 on_call: Callable[[MCPCallRecord], None] | None = None,
                 connect_timeout_s: float = 90.0, retries: int = 3,
                 backoff_s: float = 0.5) -> None:
        self.policy = policy or Policy.load()
        self.servers = {s.name: s for s in servers}
        self.on_call = on_call
        self.records: list[MCPCallRecord] = []
        self._tools: dict[str, RegisteredTool] = {}
        self._built_for: tuple[int, ...] = ()
        self._conns: dict[str, _Connection] = {}
        self._connect_timeout = connect_timeout_s
        self._retries = retries
        self._backoff = backoff_s
        self._tasks: list[asyncio.Task] = []

    # ---- lifecycle ----
    async def __aenter__(self) -> Self:
        # Independent tasks (not a task group): the hub may be closed from a different task
        # than the one that opened it (web-server lifespans, test fixtures) without breaking
        # anyio's rule that a cancel scope is exited in the task that entered it.
        for cfg in self.servers.values():
            conn = _Connection(cfg, max_connect_attempts=self._retries, backoff_s=self._backoff)
            self._conns[cfg.name] = conn
            self._tasks.append(asyncio.create_task(conn.run(), name=f"mcp:{cfg.name}"))
        for name, conn in self._conns.items():
            if await conn.wait_ready(self._connect_timeout) is None:
                log.warning("MCP server %s not connected after %.0fs: %s", name,
                            self._connect_timeout, conn.error or "still starting")
        self._sync_registry()
        return self

    async def __aexit__(self, *exc: object) -> None:
        for conn in self._conns.values():
            conn.stop()
        if not self._tasks:
            return
        _, pending = await asyncio.wait(self._tasks, timeout=15)
        for t in pending:  # a server that will not shut down cleanly
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    @property
    def tools(self) -> dict[str, RegisteredTool]:
        """The registry: every discovered tool, by qualified name ("codeintel.read_source")."""
        self._sync_registry()
        return self._tools

    def _sync_registry(self) -> None:
        """Rebuild when any connection (re)connected since the last build: a server that came
        up late, or came back with different tools, is picked up automatically."""
        gens = tuple(c.generation for c in self._conns.values())
        if gens != self._built_for:
            self._rebuild_registry()
            self._built_for = gens

    def _rebuild_registry(self) -> None:
        tools: dict[str, RegisteredTool] = {}
        for name, conn in self._conns.items():
            cfg = self.servers[name]
            hidden = set(self.policy.host_only_args) | set(cfg.bind_args)
            for t in conn.tools:
                schema = dict(t.input_schema or {"type": "object"})
                ann = t.annotations
                tools[f"{name}.{t.name}"] = RegisteredTool(
                    qualname=f"{name}.{t.name}", server=name, name=t.name,
                    description=(t.description or "").strip(), input_schema=schema,
                    visible_schema=_visible_schema(schema, hidden),
                    read_only=getattr(ann, "read_only_hint", None),
                    destructive=getattr(ann, "destructive_hint", None))
        self._tools = tools

    def status(self) -> dict[str, dict[str, Any]]:
        return {name: {"connected": c.client is not None, "tools": len(c.tools),
                       "error": c.error} for name, c in self._conns.items()}

    def available(self, server: str) -> bool:
        c = self._conns.get(server)
        return c is not None and c.client is not None

    # ---- discovery ----
    def tools_for(self, role: str) -> list[RegisteredTool]:
        return [t for q, t in sorted(self.tools.items()) if self.policy.allows(role, q)]

    def toolbox(self, role: str) -> AgentToolBox | None:
        """The tools an LLM agent may use, as a ToolBox. None if it would be empty."""
        return AgentToolBox(self, role) if self.tools_for(role) else None

    # ---- calls ----
    async def call(self, role: str, tool: str, arguments: dict[str, Any] | None = None, *,
                   approved: bool = False, progress: Callable[..., Any] | None = None,
                   timeout_s: float | None = None) -> CallResult:
        args = dict(arguments or {})
        t0 = time.monotonic()
        server = tool.split(".", 1)[0]

        def record(outcome: str, *, error: str | None = None, nbytes: int = 0,
                   attempts: int = 0) -> None:
            rec = MCPCallRecord(role, server, tool, redact(args), outcome,
                                int((time.monotonic() - t0) * 1000), nbytes, attempts, error)
            self.records.append(rec)
            if self.on_call:
                try:
                    self.on_call(rec)
                except Exception:  # tracing must never break a call
                    log.debug("on_call hook failed", exc_info=True)

        def refuse(exc: HubError) -> HubError:
            record(exc.kind, error=str(exc))
            return exc

        reg = self.tools.get(tool)
        if reg is None:
            conn = self._conns.get(server)
            why = (f"server {server!r} is unavailable ({conn.error})" if conn and not conn.tools
                   else f"unknown tool {tool!r}")
            raise refuse(ToolNotFound(why))
        if not self.policy.allows(role, tool):
            raise refuse(PermissionDenied(f"role {role!r} may not call {tool}"))
        cfg = self.servers[server]
        reserved = sorted(set(args) & (set(self.policy.host_only_args) | set(cfg.bind_args)))
        if reserved:
            raise refuse(InvalidArguments(f"argument(s) {reserved} are set by the host only"))
        try:
            jsonschema.validate(args, reg.visible_schema)
        except jsonschema.ValidationError as e:
            raise refuse(InvalidArguments(f"invalid arguments for {tool}: {e.message}")) from None
        reason = self.policy.approval_reason(tool, args)
        if reason and not approved:
            raise refuse(ApprovalRequired(reason))

        sent = {**args, **cfg.bind_args}
        if approved and "approved" in (reg.input_schema.get("properties") or {}):
            sent["approved"] = True
        timeout = timeout_s or cfg.call_timeout_s
        conn = self._conns[server]
        last_error = "not connected"
        for attempt in range(1, self._retries + 1):
            client = conn.client or await conn.wait_ready(self._connect_timeout)
            if client is None:
                conn.restart(conn.generation)
                client = await conn.wait_ready(self._connect_timeout)
            if client is None:
                last_error = f"not connected: {conn.error}"
                await anyio.sleep(self._backoff * 2 ** (attempt - 1))
                continue
            gen = conn.generation
            try:
                with anyio.fail_after(timeout):
                    res = await client.call_tool(reg.name, sent, read_timeout_seconds=timeout,
                                                 progress_callback=progress)
            except MCPError as e:
                if e.code in PROTOCOL_ERRORS:  # the server rejected the request itself
                    record("invalid", error=e.message, attempts=attempt)
                    raise InvalidArguments(f"{tool}: {e.message}") from None
                last_error = f"MCPError {e.code}: {e.message}"
            except anyio.get_cancelled_exc_class():
                raise
            except Exception as e:  # noqa: BLE001 - broken pipe, HTTP down, timeout ...
                last_error = _short(e)
            else:
                out = _convert(tool, res)
                record("tool_error" if out.is_error else "ok", nbytes=len(out.text),
                       attempts=attempt, error=out.text[:300] if out.is_error else None)
                return out
            log.warning("MCP call %s failed (attempt %d/%d): %s", tool, attempt, self._retries,
                        last_error)
            conn.restart(gen)
            await anyio.sleep(self._backoff * 2 ** (attempt - 1))
        record("transport", error=last_error, attempts=self._retries)
        raise TransportError(f"{tool}: {last_error}")

    # ---- resources and prompts (host use; not exposed to agents) ----
    async def read_resource(self, server: str, uri: str) -> str:
        client = await self._ready_client(server)
        res = await client.read_resource(uri)
        return "\n".join(getattr(c, "text", "") or "" for c in res.contents)

    async def list_resources(self, server: str) -> dict[str, list[str]]:
        client = await self._ready_client(server)
        static = await client.list_resources()
        templates = await client.list_resource_templates()
        return {"resources": [str(r.uri) for r in static.resources],
                "templates": [t.uri_template for t in templates.resource_templates]}

    async def get_prompt(self, server: str, name: str, arguments: dict[str, str]) -> str:
        client = await self._ready_client(server)
        res = await client.get_prompt(name, arguments)
        return "\n\n".join(getattr(m.content, "text", "") for m in res.messages)

    async def _ready_client(self, server: str) -> Client:
        conn = self._conns.get(server)
        client = conn and (conn.client or await conn.wait_ready(self._connect_timeout))
        if not client:
            raise TransportError(f"server {server!r} is unavailable")
        return client


# ---------------------------------------------------------------- the agents' view

class AgentToolBox:
    """A ToolBox (heisenbug.agents.base) backed by the hub, for ONE role.

    The agent sees only the tools its role is allowed. Refusals come back as tool errors,
    so the LLM can read them and correct itself."""

    def __init__(self, hub: MCPHub, role: str) -> None:
        self.hub, self.role = hub, role

    def specs(self):
        from ..llm import ToolSpec  # local import: keeps hub importable without the LLM layer
        return [ToolSpec(t.qualname, t.description, t.visible_schema)
                for t in self.hub.tools_for(self.role)]

    async def call(self, name: str, arguments: dict[str, Any]):
        from ..agents.base import ToolResult
        try:
            res = await self.hub.call(self.role, name, arguments)
        except HubError as e:
            return ToolResult(f"[{e.kind}] {e}", is_error=True)
        return ToolResult(res.text, is_error=res.is_error)


# ---------------------------------------------------------------- helpers

def _visible_schema(schema: dict[str, Any], hidden: set[str]) -> dict[str, Any]:
    """The schema without host-only/bound arguments and without noisy 'title' keys."""
    s = copy.deepcopy(schema)
    props = s.get("properties") or {}
    for h in hidden:
        props.pop(h, None)
    if "required" in s:
        s["required"] = [r for r in s["required"] if r not in hidden]
    return _strip_titles(s)


def _strip_titles(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_titles(v) for k, v in node.items()
                if not (k == "title" and isinstance(v, str))}
    if isinstance(node, list):
        return [_strip_titles(x) for x in node]
    return node


def _convert(tool: str, res: Any) -> CallResult:
    data = res.structured_content if isinstance(res.structured_content, dict) else None
    texts = [getattr(c, "text", "") for c in res.content or [] if getattr(c, "text", None)]
    if data is not None and not res.is_error:
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)
    else:
        text = "\n".join(texts)
        prefix = f"Error executing tool {tool.split('.', 1)[-1]}: "
        text = text.removeprefix(prefix)
        if data is None and texts and not res.is_error:
            try:
                parsed = json.loads(text)
                data = parsed if isinstance(parsed, dict) else {"result": parsed}
            except ValueError:
                pass
    return CallResult(tool, bool(res.is_error), text, data)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "***" if any(s in k.lower() for s in SECRET_KEYS) else redact(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value[:20]] + ([f"... {len(value) - 20} more"]
                                                   if len(value) > 20 else [])
    if isinstance(value, str) and len(value) > MAX_RECORDED_STR:
        return value[:MAX_RECORDED_STR] + f"... [{len(value)} chars]"
    return value


def _short(e: BaseException) -> str:
    if isinstance(e, BaseExceptionGroup):  # anyio task groups wrap errors
        return "; ".join(_short(x) for x in e.exceptions[:3])
    return f"{type(e).__name__}: {str(e)[:300]}"
