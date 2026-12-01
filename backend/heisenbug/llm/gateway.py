"""LLM gateway: the ONLY place that talks to an LLM provider.

In simple words:
  - `chat()`        : send messages (and optional tools), get text or tool calls back.
  - `structured()`  : get a JSON answer that MUST match a Pydantic model. If it does not
                      match, the error is shown to the model and it tries again.
  - Free-plan limits: the Groq SDK already waits and retries on "429 too many requests".
                      If the main model is still limited, we switch to the fallback model
                      (each Groq model has its own limit).
  - Every call is reported to `on_call` (for tracing). The API key is never logged.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from ..config import Settings, get_settings
from .types import ChatResult, LLMCallRecord, LLMError, ToolCall, ToolSpec

T = TypeVar("T", bound=BaseModel)


def wire_name(name: str) -> str:
    """Groq/OpenAI function names may not contain dots: 'codeintel.read' -> 'codeintel__read'."""
    return name.replace(".", "__")


def real_name(name: str) -> str:
    return name.replace("__", ".")


class Provider(Protocol):
    name: str

    async def chat(self, *, model: str, messages: list[dict], tools: list[ToolSpec] | None,
                   json_mode: bool, tool_choice: str | None) -> ChatResult: ...


class RateLimited(Exception):
    """Provider says: too many requests, even after its own retries."""


class GroqProvider:
    name = "groq"

    def __init__(self, settings: Settings) -> None:
        from groq import AsyncGroq

        if settings.groq_api_key is None:
            raise LLMError("GROQ_API_KEY is not set (add it to .env)")
        # max_retries: the SDK waits (honouring Retry-After) and retries 429 / 5xx by itself.
        self._client = AsyncGroq(api_key=settings.groq_api_key.get_secret_value(),
                                 timeout=settings.llm_timeout_s, max_retries=3)
        self._effort = settings.groq_reasoning_effort

    async def chat(self, *, model: str, messages: list[dict], tools: list[ToolSpec] | None,
                   json_mode: bool, tool_choice: str | None) -> ChatResult:
        import groq

        kwargs: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0}
        if model.startswith("openai/gpt-oss"):
            kwargs["reasoning_effort"] = self._effort  # thinking tokens count toward the limit
        elif "qwen" in model:
            kwargs["reasoning_format"] = "hidden"  # do not put <think> text in the answer
        if tools:
            kwargs["tools"] = [{"type": "function",
                                "function": {"name": wire_name(t.name), "description": t.description,
                                             "parameters": t.input_schema}} for t in tools]
            kwargs["tool_choice"] = tool_choice or "auto"
        elif json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            r = await self._client.chat.completions.create(**kwargs)
        except groq.RateLimitError as e:
            raise RateLimited(str(e)[:600]) from e  # keeps "per day" vs "per minute"
        except groq.BadRequestError as e:
            if "tool_use_failed" not in str(e) and "output_parse_failed" not in str(e):
                raise
            # The MODEL produced a broken tool call (e.g. prose as arguments). Report it back
            # instead of failing, so the agent loop can let the model correct itself.
            body = getattr(e, "body", None)
            err = body.get("error", body) if isinstance(body, dict) else {}
            return ChatResult(content="", model=model,
                              malformed=str(err.get("message") or e)[:300],
                              malformed_output=str(err.get("failed_generation") or "")[:12000])
        msg = r.choices[0].message
        calls = []
        for c in msg.tool_calls or []:
            raw = c.function.arguments or "{}"
            try:
                args = json.loads(raw)
            except json.JSONDecodeError:
                args = {"__invalid_json__": raw[:500]}
            calls.append(ToolCall(id=c.id, name=real_name(c.function.name), arguments=args,
                                  raw_arguments=raw[:2000]))
        usage = r.usage
        return ChatResult(content=msg.content or "", tool_calls=calls, model=r.model,
                          prompt_tokens=usage.prompt_tokens if usage else 0,
                          completion_tokens=usage.completion_tokens if usage else 0)


class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: Settings) -> None:
        import ollama

        self._client = ollama.AsyncClient(host=settings.ollama_host, timeout=settings.llm_timeout_s)
        self._num_ctx = settings.llm_num_ctx

    async def chat(self, *, model: str, messages: list[dict], tools: list[ToolSpec] | None,
                   json_mode: bool, tool_choice: str | None) -> ChatResult:
        kwargs: dict[str, Any] = {"model": model, "messages": messages,
                                  "options": {"temperature": 0, "num_ctx": self._num_ctx}}
        if "qwen3" in model:
            kwargs["think"] = False
        if tools:
            kwargs["tools"] = [{"type": "function",
                                "function": {"name": wire_name(t.name), "description": t.description,
                                             "parameters": t.input_schema}} for t in tools]
        elif json_mode:
            kwargs["format"] = "json"
        r = await self._client.chat(**kwargs)
        calls = [ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name=real_name(c.function.name),
                          arguments=dict(c.function.arguments or {}),
                          raw_arguments=json.dumps(c.function.arguments)[:2000])
                 for c in (r.message.tool_calls or [])]
        return ChatResult(content=r.message.content or "", tool_calls=calls, model=model,
                          prompt_tokens=r.prompt_eval_count or 0, completion_tokens=r.eval_count or 0)


class LLMGateway:
    def __init__(self, provider: Provider, models: list[str],
                 on_call: Callable[[LLMCallRecord], None] | None = None) -> None:
        if not models:
            raise ValueError("at least one model is needed")
        self.provider = provider
        self.models = models  # [main, fallback, ...]
        self.on_call = on_call
        self.calls = 0

    @classmethod
    def from_settings(cls, settings: Settings | None = None,
                      on_call: Callable[[LLMCallRecord], None] | None = None) -> LLMGateway:
        s = settings or get_settings()
        if s.llm_provider == "groq":
            models = [m for m in (s.groq_model, s.groq_fallback_model) if m]
            return cls(GroqProvider(s), models, on_call)
        return cls(OllamaProvider(s), [s.model], on_call)

    def _record(self, rec: LLMCallRecord) -> None:
        self.calls += 1
        if self.on_call:
            self.on_call(rec)

    async def chat(self, *, agent: str, messages: list[dict], tools: list[ToolSpec] | None = None,
                   json_mode: bool = False, tool_choice: str | None = None) -> ChatResult:
        """Try the main model; on rate limit, try the next model. Records every attempt."""
        last_error = "no attempt"
        for i, model in enumerate(self.models):
            t0 = time.perf_counter()
            try:
                result = await self.provider.chat(model=model, messages=messages, tools=tools,
                                                  json_mode=json_mode, tool_choice=tool_choice)
            except RateLimited as e:
                last_error = f"rate limited on {model}: {e}"
                self._record(LLMCallRecord(agent, model, False, _ms(t0), fallback=i > 0,
                                           error=last_error))
                continue
            except Exception as e:
                self._record(LLMCallRecord(agent, model, False, _ms(t0), fallback=i > 0,
                                           error=f"{type(e).__name__}: {str(e)[:200]}"))
                raise LLMError(f"{agent}: LLM call failed: {type(e).__name__}: {str(e)[:300]}") from e
            self._record(LLMCallRecord(agent, result.model or model, True, _ms(t0),
                                       result.prompt_tokens, result.completion_tokens,
                                       fallback=i > 0))
            return result
        raise LLMError(f"{agent}: every model is rate limited ({last_error})")

    async def structured(self, *, agent: str, system: str, user: str, schema: type[T],
                         max_attempts: int = 3,
                         check: Callable[[T], list[str]] | None = None) -> T:
        """Ask for JSON matching `schema`. Invalid answers are sent back with the error.

        `check` adds rules the schema cannot express (e.g. "only use tests that exist").
        It returns a list of problems; an empty list means the answer is accepted.
        """
        messages = [
            {"role": "system", "content": system + "\n\nReply with ONE JSON object that matches "
                                                   "this JSON schema:\n"
                                                   + json.dumps(schema.model_json_schema())},
            {"role": "user", "content": user},
        ]
        error = ""
        for _ in range(max_attempts):
            result = await self.chat(agent=agent, messages=messages, json_mode=True)
            try:
                value = schema.model_validate_json(result.content)
                problems = check(value) if check else []
                if not problems:
                    return value
                error = "; ".join(problems[:6])
            except ValidationError as e:
                error = _short_validation_error(e)
            if error:
                messages += [{"role": "assistant", "content": result.content[:4000]},
                             {"role": "user", "content": f"Your JSON was invalid: {error}. "
                                                         "Reply again with corrected JSON only."}]
        raise LLMError(f"{agent}: no valid {schema.__name__} after {max_attempts} attempts: {error}")


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _short_validation_error(e: ValidationError) -> str:
    parts = [f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}"
             for err in e.errors()[:5]]
    return "; ".join(parts)
