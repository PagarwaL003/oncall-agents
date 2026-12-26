"""Read the stack's containers through Docker. Changes go through stackctl.core, which records them."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from mcp.server.mcpserver.exceptions import ToolError

from stackctl import core

from ..common import parse_time
from .catalog import VISIBLE_ROLES

ROLE_LABEL = "oncall.role"


@dataclass(frozen=True)
class Container:
    service: str
    name: str
    role: str
    state: str  # running, exited, restarting, ...
    health: str  # healthy, unhealthy, starting, or "" without a health check
    image: str
    exit_code: int | None
    started_at: float | None
    finished_at: float | None
    restarts: int

    @property
    def ready(self) -> bool:
        return self.state == "running" and self.health in ("", "healthy")


def _labels(raw: str) -> dict[str, str]:
    return dict(item.split("=", 1) for item in raw.split(",") if "=" in item)


def _compose_rows() -> list[dict]:
    try:
        text = core.compose("ps", "--all", "--format", "json", capture=True).stdout.strip()
    except core.StackError as exc:
        raise ToolError(f"Docker did not answer: {exc}") from None
    if not text:
        return []
    return json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]


def containers() -> list[Container]:
    """The app and data containers, with exact start and stop times from docker inspect."""
    rows = [r for r in _compose_rows() if _labels(r.get("Labels", "")).get(ROLE_LABEL) in VISIBLE_ROLES]
    times: dict[str, tuple[float | None, float | None, int]] = {}
    if rows:
        fmt = "{{.Name}}|{{.State.StartedAt}}|{{.State.FinishedAt}}|{{.RestartCount}}"
        out = core.run(["docker", "inspect", "--format", fmt, *(r["Name"] for r in rows)], capture=True, check=False)
        for line in out.stdout.splitlines():
            parts = line.split("|")
            if len(parts) == 4:
                times[parts[0].lstrip("/")] = (parse_time(parts[1]), parse_time(parts[2]), int(parts[3] or 0))
    result = []
    for r in rows:
        started, finished, restarts = times.get(r["Name"], (None, None, 0))
        running = r.get("State") == "running"
        result.append(
            Container(
                service=r.get("Service", ""),
                name=r["Name"],
                role=_labels(r.get("Labels", ""))[ROLE_LABEL],
                state=r.get("State", ""),
                health=r.get("Health", "") or "",
                image=r.get("Image", ""),
                exit_code=None if running else r.get("ExitCode"),
                started_at=started,
                finished_at=None if running else finished,
                restarts=restarts,
            )
        )
    return sorted(result, key=lambda c: (c.role, c.service))


def find(service: str) -> Container:
    visible = containers()
    for c in visible:
        if c.service == service:
            return c
    names = ", ".join(c.service for c in visible) or "none"
    raise ToolError(f"Unknown service '{service}'. Services you can see: {names}.")


def console_lines(container: Container, lines: int) -> list[tuple[float | None, str]]:
    """The last lines a container wrote to stdout and stderr, oldest first, as (time, text)."""
    proc = subprocess.run(
        ["docker", "logs", "--tail", str(lines), "--timestamps", container.name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise ToolError(f"docker logs failed for {container.service}: {proc.stderr.strip()[:300]}")
    out = []
    for raw in (proc.stdout + proc.stderr).splitlines():
        stamp, _, text = raw.partition(" ")
        out.append((parse_time(stamp), text))
    out.sort(key=lambda item: item[0] or 0.0)
    return out[-lines:]
