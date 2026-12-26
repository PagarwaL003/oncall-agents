"""Saved state: an incident is written to disk after every step, so a run can be resumed.

incidents/<id>/
    state.json     this Incident: what is done, what each agent found, the diagnosis, the fix
    events.jsonl   the trace: every agent run, model call and tool call, with timings
    audit.jsonl    the hash-chained audit log of tool calls, refusals and approvals
    postmortem.md  the write-up, once the incident is closed
    report.html    the incident page

A resumed run skips every phase in `done` and every investigator whose findings are saved; an
agent interrupted halfway starts that agent again (agents are short, so nothing finer is kept).
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

INCIDENTS_DIR = Path(os.environ.get("ONCALL_INCIDENTS_DIR", Path(__file__).resolve().parent.parent / "incidents"))


def new_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)


@dataclass
class Incident:
    id: str
    mode: str  # team | solo
    model: str
    created_at: str
    status: str = "investigating"  # investigating | diagnosed | fixing | resolved | unresolved | escalated | refused | failed
    done: list[str] = field(default_factory=list)  # finished phases, in order
    brief: str | None = None
    alerts: list[dict[str, Any]] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    findings: dict[str, dict[str, Any]] = field(default_factory=dict)  # investigator -> AgentRun
    diagnosis: dict[str, Any] | None = None
    diagnosis_run: dict[str, Any] | None = None
    remediation: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None
    postmortem: str | None = None
    progress: list[str] = field(default_factory=list)  # human-readable steps, newest last
    error: str | None = None
    note: str | None = None  # what the person who started it said (a user report, say)
    trace_id: str | None = None
    finished_at: str | None = None

    # -- storage ----------------------------------------------------------------------------

    @property
    def dir(self) -> Path:
        return self.root / self.id

    root: Path = field(default=INCIDENTS_DIR, repr=False, compare=False)

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        data.pop("root")
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        tmp.replace(self.dir / "state.json")

    @classmethod
    def load(cls, incident_id: str, root: Path = INCIDENTS_DIR) -> Incident:
        path = root / incident_id / "state.json"
        if not path.exists():
            raise FileNotFoundError(f"no incident {incident_id!r} in {root}")
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f for f in cls.__dataclass_fields__ if f != "root"}
        return cls(**{k: v for k, v in data.items() if k in known}, root=root)

    def step(self, message: str) -> None:
        """Record a progress line and checkpoint."""
        self.progress.append(f"{datetime.now(UTC).strftime('%H:%M:%S')} {message}")
        self.save()

    def finish(self, phase: str) -> None:
        if phase not in self.done:
            self.done.append(phase)
        self.save()

    def usage(self) -> dict[str, Any]:
        runs = list(self.findings.values()) + ([self.diagnosis_run] if self.diagnosis_run else [])
        if self.plan and isinstance(self.plan.get("_run"), dict):
            runs.append(self.plan["_run"])
        return {
            "agents": len(runs),
            "tool_calls": sum(len(r.get("tool_calls", [])) for r in runs),
            "input_tokens": sum(r.get("input_tokens", 0) for r in runs),
            "output_tokens": sum(r.get("output_tokens", 0) for r in runs),
            "model_seconds": round(sum(r.get("seconds", 0.0) for r in runs), 1),
        }


def list_incidents(root: Path = INCIDENTS_DIR) -> list[Incident]:
    if not root.exists():
        return []
    out = []
    for path in sorted(root.iterdir(), reverse=True):
        if (path / "state.json").exists():
            try:
                out.append(Incident.load(path.name, root))
            except (json.JSONDecodeError, TypeError):
                continue
    return out
