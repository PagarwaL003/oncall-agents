"""An append-only audit log of everything the agents did to the stack, and every refusal.

Each record carries the hash of the one before it, so editing or deleting a line breaks the chain
and `verify` says where. The agents cannot reach this file: no tool reads or writes it.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


def _digest(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: Path | None):
        self.path = path
        self.records: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._last = GENESIS
        if path is not None and path.exists():
            existing = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.records = existing
            if existing:
                self._last = existing[-1]["hash"]

    def write(self, kind: str, agent: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            record = {"seq": len(self.records) + 1, "time": round(time.time(), 3), "kind": kind, "agent": agent, **data, "prev": self._last}
            record["hash"] = _digest(record)
            self._last = record["hash"]
            self.records.append(record)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, default=str) + "\n")
            return record


def verify(path: Path) -> list[str]:
    """Problems in the hash chain of an audit file; empty when it is intact."""
    problems = []
    prev = GENESIS
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"line {n}: not JSON")
            break
        if record.get("prev") != prev:
            problems.append(f"line {n}: does not follow the line before it (a line was removed or reordered)")
        if record.get("hash") != _digest(record):
            problems.append(f"line {n}: its content was changed after it was written")
        prev = record.get("hash", "")
    return problems
