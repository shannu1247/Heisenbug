"""The permission policy (config/permissions.yaml): allowlist + approval rules.

Deny by default. A role (an LLM agent or a graph node) may call a tool only if the policy
lists it. Some tools additionally need a human "approve" before every call.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_POLICY = Path(__file__).resolve().parents[3] / "config" / "permissions.yaml"


@dataclass(frozen=True)
class ApprovalRule:
    tool: str
    when: dict[str, Any] = field(default_factory=dict)

    def matches(self, tool: str, args: dict[str, Any]) -> bool:
        if not fnmatch.fnmatchcase(tool, self.tool):
            return False
        if not self.when:
            return True
        for key, value in self.when.items():
            if key == "perturbation":  # e.g. {perturbation: network}: that kind, switched on
                if not any(p.get("kind") == value and (p.get("params") or {}).get("enabled", True)
                           for p in args.get("perturbations") or []):
                    return False
            elif args.get(key) != value:
                return False
        return True


@dataclass
class Policy:
    agents: dict[str, list[str]]
    approvals: list[ApprovalRule]
    host_only_args: frozenset[str] = frozenset({"approved"})

    @classmethod
    def load(cls, path: Path | None = None) -> Policy:
        data = yaml.safe_load((path or DEFAULT_POLICY).read_text(encoding="utf-8")) or {}
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict) -> Policy:
        if data.get("default", "deny") != "deny":
            raise ValueError("only 'default: deny' policies are supported")
        return cls(agents={k: list(v or []) for k, v in (data.get("agents") or {}).items()},
                   approvals=[ApprovalRule(r["tool"], r.get("when") or {})
                              for r in data.get("require_approval") or []],
                   host_only_args=frozenset(data.get("host_only_args") or ["approved"]))

    def allows(self, role: str, tool: str) -> bool:
        return any(fnmatch.fnmatchcase(tool, pat) for pat in self.agents.get(role, []))

    def approval_reason(self, tool: str, args: dict[str, Any]) -> str | None:
        for rule in self.approvals:
            if rule.matches(tool, args):
                return f"{tool} needs human approval" + (f" when {rule.when}" if rule.when else "")
        return None
