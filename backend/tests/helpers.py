"""Shared test doubles: a scripted LLM provider and a fake tool box."""

from heisenbug.agents.base import ToolResult
from heisenbug.llm import ChatResult, ToolCall, ToolSpec


class Scripted:
    """Fake provider: returns the next scripted answer; remembers what it was sent."""

    name = "scripted"

    def __init__(self, answers):
        self.answers = list(answers)
        self.sent = []

    async def chat(self, *, model, messages, tools, json_mode, tool_choice):
        self.sent.append({"model": model, "messages": [dict(m) for m in messages]})
        if not self.answers:
            raise AssertionError("the LLM was called more times than the test expected")
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        if isinstance(a, str):
            return ChatResult(content=a, model=model)
        return a


def calls(*pairs):
    return ChatResult(content="", tool_calls=[
        ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(pairs)])


class FakeTools:
    def __init__(self):
        self.ran = []

    def specs(self):
        return [ToolSpec("codeintel.read_source", "read a file",
                         {"type": "object", "properties": {"path": {"type": "string"}},
                          "required": ["path"], "additionalProperties": False})]

    async def call(self, name, arguments):
        self.ran.append((name, arguments))
        return ToolResult("x" * 5000 if arguments["path"] == "big.py" else "def test(): ...")
