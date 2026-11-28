"""The standard set of MCP servers for one repository, and a helper to run testlab over HTTP.

  codeintel  stdio            python -m mcp_servers.codeintel.server --repo <repo>
  cihistory  stdio            python -m mcp_servers.cihistory.server --db data/app.db
  git        stdio            python -m mcp_server_git --repository <git root>  (third-party)
  testlab    Streamable HTTP  python -m mcp_servers.testlab.server --repo <repo> --port N
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from mcp import StdioServerParameters

from .hub import ServerConfig

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"


def git_root(repo: Path) -> Path | None:
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
                             check=False, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def _py(module: str, *args: str) -> StdioServerParameters:
    # PYTHONPATH so the servers import this checkout even when it is not pip-installed.
    return StdioServerParameters(command=sys.executable, args=["-m", module, *args],
                                 cwd=str(ROOT),
                                 env={"PYTHONPATH": f"{ROOT}{';' if sys.platform == 'win32' else ':'}"
                                                    f"{ROOT / 'backend'}",
                                      "PYTHONIOENCODING": "utf-8"})


def local_servers(repo: Path, *, testlab_url: str | None = None, ci_db: Path | None = None,
                  ci_inbox: Path | None = None, with_git: bool = True) -> list[ServerConfig]:
    repo = repo.resolve()
    logs = DATA / "logs"
    servers = [
        ServerConfig("codeintel", _py("mcp_servers.codeintel.server", "--repo", str(repo)),
                     call_timeout_s=60, errlog=logs / "mcp_codeintel.log"),
        ServerConfig("cihistory", _py("mcp_servers.cihistory.server",
                                      "--db", str(ci_db or DATA / "app.db"),
                                      "--inbox", str(ci_inbox or DATA / "ci")),
                     call_timeout_s=30, errlog=logs / "mcp_cihistory.log"),
    ]
    root = git_root(repo) if with_git else None
    if root is not None:
        # repo_path is BOUND: the LLM never chooses which repository git reads.
        servers.append(ServerConfig("git", _py("mcp_server_git", "--repository", str(root)),
                                    bind_args={"repo_path": str(root)}, call_timeout_s=30,
                                    errlog=logs / "mcp_git.log"))
    if testlab_url:
        servers.append(ServerConfig("testlab", testlab_url, call_timeout_s=3600))
    return servers


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def serve_testlab_http(repo: Path, port: int | None = None, *, startup_s: float = 60.0,
                 ) -> Iterator[str]:
    """Start the testlab server as a separate process; yield its MCP URL; stop it after."""
    port = port or free_port()
    logs = DATA / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    params = _py("mcp_servers.testlab.server", "--repo", str(repo.resolve()), "--port", str(port))
    with open(logs / "mcp_testlab.log", "a", encoding="utf-8") as errlog:
        proc = subprocess.Popen([params.command, *params.args], cwd=params.cwd,
                                env={**os.environ, **(params.env or {})},
                                stdout=errlog, stderr=errlog)
        try:
            deadline = time.monotonic() + startup_s
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f"testlab server exited with code {proc.returncode}; "
                                       f"see {logs / 'mcp_testlab.log'}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise RuntimeError("testlab server did not start in time") from None
                    time.sleep(0.2)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
