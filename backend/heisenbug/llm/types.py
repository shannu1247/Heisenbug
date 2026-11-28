"""Provider-neutral message and result types. Groq and Ollama both map to these."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolSpec:
    """A tool as the LLM sees it: name, description, JSON schema of its inputs."""

    name: str  # e.g. "codeintel.read_source"
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""  # what the model actually sent (for error messages)


@dataclass
class ChatResult:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # The provider rejected the model's own output as an invalid tool call (Groq 400
    # "tool_use_failed"). Not a crash: the agent loop asks the model to try again.
    malformed: str | None = None
    malformed_output: str = ""  # what the model actually generated (may hold a usable answer)


@dataclass
class LLMCallRecord:
    """One LLM call, for tracing (Phase 16). Never contains the API key."""

    agent: str
    model: str
    ok: bool
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    attempt: int = 1
    fallback: bool = False
    error: str | None = None


class LLMError(RuntimeError):
    """The LLM could not give a usable answer (after retries and fallback)."""
