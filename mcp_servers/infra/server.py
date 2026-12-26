"""MCP server for the shop's infrastructure.

Read-only tools: containers, the change log, each service's settings, and container console logs.
Four tools change the stack (restart, start, rollback, update_config). Each runs only after a human
approves it through the client (MCP elicitation), and each is recorded in the change log under the
actor `oncall-agent`, next to the deploys and config changes made by people and release bots.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field

from stackctl import core

from ..common import clock, parse_time, result, tool, when
from . import stack
from .catalog import TUNABLES

ACTOR = os.environ.get("INFRA_ACTOR", "oncall-agent")
READY_TIMEOUT_S = 90.0
POLL_S = 2.0

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
ADDITIVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

INSTRUCTIONS = (
    "The shop's containers, its change log (deploys, config changes, on-call actions), each service's "
    "settings and container console logs. Four tools change the stack: restart_service, start_service, "
    "rollback_service and update_config. Each asks a human to approve first and is recorded in the "
    "change log. All times are UTC."
)

mcp = MCPServer("oncall-infra", version="0.1.0", instructions=INSTRUCTIONS)

Service = Annotated[str, Field(description="Service name as list_containers shows it, for example 'orders' or 'redis'.")]
AppService = Annotated[str, Field(description="An app service: gateway, orders, payments or inventory.")]
Reason = Annotated[
    str, Field(description="Why, in one sentence. The human who approves reads it, and the change log keeps it.")
]


class Approval(BaseModel):
    approve: bool = Field(description="Approve this action?")


class ContainerInfo(BaseModel):
    service: str
    role: str
    state: str
    health: str
    image: str
    exit_code: int | None = None
    started_at: float | None = None
    finished_at: float | None = None
    restarts: int = 0


class ContainerList(BaseModel):
    containers: list[ContainerInfo]


class Change(BaseModel):
    ts: float
    kind: str
    service: str
    actor: str | None = None
    key: str | None = None
    before: str | None = None
    after: str | None = None
    note: str | None = None


class ChangeList(BaseModel):
    window_minutes: int
    changes: list[Change]


class Setting(BaseModel):
    key: str
    value: str
    default: str
    overridden: bool
    description: str


class ServiceConfig(BaseModel):
    service: str
    version: str
    releases: list[str]
    settings: list[Setting]
    other_overrides: list[str] = []  # set outside the catalog; values hidden


class ConsoleLog(BaseModel):
    service: str
    state: str
    lines: list[str]


class ActionResult(BaseModel):
    action: str
    service: str
    summary: str
    state: str
    ready: bool
    waited_s: float


def _state(c: stack.Container) -> str:
    """running (healthy), exited (exit code 0), ..."""
    if c.state == "running":
        return f"running ({c.health})" if c.health else "running"
    return f"{c.state} (exit code {c.exit_code})" if c.exit_code is not None else c.state


def _app_service(service: str) -> str:
    name = service.strip()
    if name not in core.APP_SERVICES:
        raise ToolError(f"'{service}' is not an app service. App services: {', '.join(core.APP_SERVICES)}.")
    return name


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


# Read-only tools


@tool(mcp, title="Containers", annotations=READ_ONLY)
async def list_containers() -> Annotated[CallToolResult, ContainerList]:
    """List the shop's containers (app services, and the Postgres and Redis data stores): whether
    each is running and healthy, its image, when it started or stopped, and its restart count.
    The data stores export no metrics, so this is where to see whether they are up."""
    found = await asyncio.to_thread(stack.containers)
    report = ContainerList(
        containers=[
            ContainerInfo(
                service=c.service,
                role=c.role,
                state=c.state,
                health=c.health,
                image=c.image,
                exit_code=c.exit_code,
                started_at=c.started_at,
                finished_at=c.finished_at,
                restarts=c.restarts,
            )
            for c in found
        ]
    )
    now = time.time()
    lines = ["Containers (app services and data stores):"]
    for c in found:
        if c.state == "running":
            since = f", up since {when(c.started_at, now)}" if c.started_at else ""
        else:
            since = f" at {when(c.finished_at, now)}" if c.finished_at else ""
        state = _state(c) if c.state == "running" else _state(c).upper()
        lines.append(f"  {c.service} ({c.role}): {state}{since}, image {c.image}, {c.restarts} restarts")
    if not found:
        lines.append("  none found. Is the stack up?")
    return result("\n".join(lines), report)


@tool(mcp, title="Recent changes", annotations=READ_ONLY)
async def recent_changes(
    minutes: Annotated[int, Field(ge=1, le=1440, description="Minutes to look back, 1 to 1440 (in minutes: an hour is 60, a day 1440).")] = 120,
    service: Annotated[str, Field(description="Only changes to this service; empty for all.")] = "",
) -> Annotated[CallToolResult, ChangeList]:
    """List recent deploys, config changes and on-call actions from the change log, newest first:
    when, what changed (before -> after), who did it and their note. Use it to see whether a change
    lines up with the start of an incident."""
    entries = await asyncio.to_thread(core.read_changes)
    now = time.time()
    wanted = service.strip()
    changes = []
    for e in entries:
        ts = parse_time(e.get("ts"))
        if ts is None or ts < now - minutes * 60 or (wanted and e.get("service") != wanted):
            continue
        changes.append(
            Change(
                ts=ts,
                kind=str(e.get("kind", "?")),
                service=str(e.get("service", "?")),
                actor=_text(e.get("actor")),
                key=_text(e.get("key")),
                before=_text(e.get("before")),
                after=_text(e.get("after")),
                note=_text(e.get("note")),
            )
        )
    changes.sort(key=lambda c: -c.ts)
    report = ChangeList(window_minutes=minutes, changes=changes)
    scope = f" to {wanted}" if wanted else ""
    if not changes:
        return result(f"No deploys, config changes or on-call actions{scope} in the last {minutes}m.", report)
    lines = [f"Changes{scope} in the last {minutes}m, newest first:"]
    for c in changes:
        if c.kind == "deploy":
            what = f"deploy {c.service} {c.before} -> {c.after}"
        elif c.kind == "config":
            what = f"config {c.service} {c.key}: {c.before or '(default)'} -> {c.after or '(default)'}"
        else:
            what = f"{c.kind} {c.service}"
        note = f': "{c.note}"' if c.note else ""
        lines.append(f"  {when(c.ts, now)} {what}, by {c.actor or 'unknown'}{note}")
    return result("\n".join(lines), report)


@tool(mcp, title="Service settings", annotations=READ_ONLY)
async def get_config(service: AppService) -> Annotated[CallToolResult, ServiceConfig]:
    """Show an app service's deployed version, the releases it can run, and each setting you can
    change, with its current value, its default and what it does: timeouts and connection pool
    sizes, for example."""
    name = _app_service(service)
    version, overrides = await asyncio.gather(
        asyncio.to_thread(core.current_version, name), asyncio.to_thread(core.current_config, name)
    )
    tunables = TUNABLES.get(name, {})
    settings = [
        Setting(
            key=key,
            value=overrides.get(key, t.default),
            default=t.default,
            overridden=key in overrides,
            description=t.description,
        )
        for key, t in tunables.items()
    ]
    report = ServiceConfig(
        service=name,
        version=version,
        releases=list(core.RELEASES),
        settings=settings,
        other_overrides=sorted(k for k in overrides if k not in tunables),
    )
    lines = [f"{name} runs version {version} (releases available: {', '.join(core.RELEASES)})."]
    if settings:
        lines.append("Settings you can change:")
        for s in settings:
            where = f"changed from the default {s.default}" if s.overridden else "the default"
            lines.append(f"  {s.key} = {s.value} ({where}): {s.description}")
    else:
        lines.append(f"{name} has no settings you can change.")
    if report.other_overrides:
        lines.append(f"Other overrides, values hidden: {', '.join(report.other_overrides)}")
    return result("\n".join(lines), report)


@tool(mcp, title="Container console logs", annotations=READ_ONLY)
async def container_logs(
    service: Service,
    lines: Annotated[int, Field(ge=1, le=200, description="How many of the last lines, 1 to 200.")] = 40,
) -> Annotated[CallToolResult, ConsoleLog]:
    """Show the last lines a container wrote to its console, with times. Useful for Postgres and
    Redis, which send no logs to Loki, and for a container that keeps crashing."""
    c = await asyncio.to_thread(stack.find, service.strip())
    entries = await asyncio.to_thread(stack.console_lines, c, lines)
    shown = [f"{clock(ts) if ts else '?'} {text[:300]}" for ts, text in entries]
    report = ConsoleLog(service=c.service, state=_state(c), lines=shown)
    head = f"Last {len(shown)} console lines of {c.service} ({_state(c)}):"
    return result("\n".join([head, *shown]) if shown else f"{c.service} ({_state(c)}) wrote nothing yet.", report)


# Tools that change the stack. The resolvers run before the tool body: they check the request,
# refuse no-ops without bothering anyone, and ask the human with a precise question.


def _approved(approval: Approval, what: str) -> None:
    if not approval.approve:
        raise ToolError(f"Not done: the human did not approve ({what}).")


async def _wait_ready(ctx: Context, service: str) -> tuple[stack.Container, float]:
    started = time.monotonic()
    while True:
        c = await asyncio.to_thread(stack.find, service)
        waited = time.monotonic() - started
        if c.ready or waited >= READY_TIMEOUT_S:
            return c, waited
        await ctx.report_progress(waited, total=READY_TIMEOUT_S, message=f"waiting for {service}: {_state(c)}")
        await asyncio.sleep(POLL_S)


async def _act(ctx: Context, action: str, service: str, call: Callable[[], Any], done: str) -> CallToolResult:
    try:
        await asyncio.to_thread(call)
    except core.StackError as exc:
        raise ToolError(f"{action} of {service} failed: {exc}") from None
    c, waited = await _wait_ready(ctx, service)
    summary = f"{done}. {service} is {_state(c)} after {waited:.0f}s."
    if not c.ready:
        summary += " It is not ready yet: check list_containers and container_logs."
    summary += f" Recorded in the change log by {ACTOR}."
    report = ActionResult(action=action, service=service, summary=summary, state=_state(c), ready=c.ready, waited_s=round(waited, 1))
    return result(summary, report)


async def confirm_restart(service: str, reason: str) -> Elicit[Approval]:
    c = await asyncio.to_thread(stack.find, service.strip())
    return Elicit(f"Restart {c.service} (now {_state(c)})? The on-call agent's reason: {reason}", Approval)


@tool(mcp, title="Restart a service", annotations=DESTRUCTIVE)
async def restart_service(
    ctx: Context, service: Service, reason: Reason, approval: Annotated[Approval, Resolve(confirm_restart)]
) -> Annotated[CallToolResult, ActionResult]:
    """Restart a container (an app service, Postgres or Redis) once a human approves. Requests in
    flight fail while it restarts. A restart clears in-process state such as leaked connections."""
    name = service.strip()
    _approved(approval, f"restart {name}")
    return await _act(ctx, "restart", name, lambda: core.restart(name, actor=ACTOR, note=reason), f"Restarted {name}")


async def confirm_start(service: str, reason: str) -> Elicit[Approval]:
    c = await asyncio.to_thread(stack.find, service.strip())
    if c.state == "running":
        raise ToolError(f"{c.service} is already running ({_state(c)}); nothing to start.")
    return Elicit(f"Start {c.service} (now {_state(c)})? The on-call agent's reason: {reason}", Approval)


@tool(mcp, title="Start a stopped service", annotations=ADDITIVE)
async def start_service(
    ctx: Context, service: Service, reason: Reason, approval: Annotated[Approval, Resolve(confirm_start)]
) -> Annotated[CallToolResult, ActionResult]:
    """Start a container that is not running (an app service, Postgres or Redis) once a human
    approves."""
    name = service.strip()
    _approved(approval, f"start {name}")
    return await _act(ctx, "start", name, lambda: core.start(name, actor=ACTOR, note=reason), f"Started {name}")


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def rollback_target(service: str) -> tuple[str, str]:
    """(current version, the version before the latest deploy), from the change log.

    A rollback only undoes an upgrade. When the latest deploy already moved the service to an
    older release (often it was itself a rollback), undoing it would bring the bad release back,
    so that is refused.
    """
    current = core.current_version(service)
    latest = next(
        (e for e in reversed(core.read_changes()) if e.get("kind") == "deploy" and e.get("service") == service), None
    )
    if latest is None or latest.get("after") != current or not latest.get("before"):
        raise ToolError(f"{service} runs {current} and the change log has no deploy of it to undo; nothing to roll back.")
    previous = str(latest["before"])
    if _release(previous) >= _release(current):
        raise ToolError(
            f"{service} runs {current}, and its latest deploy ({previous} -> {current}) was not an upgrade, "
            "so there is nothing to roll back."
        )
    return current, previous


async def confirm_rollback(service: str, reason: str) -> Elicit[Approval]:
    name = _app_service(service)
    current, previous = await asyncio.to_thread(rollback_target, name)
    return Elicit(f"Roll back {name} from {current} to {previous}? The on-call agent's reason: {reason}", Approval)


@tool(mcp, title="Roll back a deploy", annotations=DESTRUCTIVE)
async def rollback_service(
    ctx: Context, service: AppService, reason: Reason, approval: Annotated[Approval, Resolve(confirm_rollback)]
) -> Annotated[CallToolResult, ActionResult]:
    """Undo a bad deploy: put an app service back on the release it ran before its latest deploy,
    once a human approves. The container is replaced, so requests in flight fail."""
    name = _app_service(service)
    _approved(approval, f"roll back {name}")
    current, previous = await asyncio.to_thread(rollback_target, name)
    return await _act(
        ctx,
        "rollback",
        name,
        lambda: core.deploy(name, previous, actor=ACTOR, note=f"rollback: {reason}"),
        f"Rolled back {name} from {current} to {previous}",
    )


def setting_change(service: str, key: str, value: str) -> tuple[str, str, str | None, str | None]:
    """Check a requested setting change: (service, key, current override, new override). An
    override of None means the default."""
    name = _app_service(service)
    tunables = TUNABLES.get(name, {})
    k = key.strip().upper()
    if k not in tunables:
        raise ToolError(f"{name} has no setting '{key}'. Settings you can change on {name}: {', '.join(tunables) or 'none'}.")
    raw = value.strip()
    if raw == "" or raw.lower() == "default":
        new = None
    else:
        try:
            new = tunables[k].check(raw)
        except ValueError as exc:
            raise ToolError(f"{k} {exc}") from None
    before = core.current_config(name).get(k)
    t = tunables[k]

    def effective(override: str | None) -> str:
        """The value the service runs with, normalized: '2' and '2.0' are the same timeout."""
        raw = t.default if override is None else override
        try:
            return t.check(raw)
        except ValueError:
            return raw

    if before == new or effective(before) == effective(new):
        if before is None:
            current = f"at its default ({t.default})"
        elif effective(before) == effective(None):
            current = f"{before}, the same as its default"
        else:
            current = before
        raise ToolError(f"{k} on {name} is already {current}; nothing to change.")
    return name, k, before, new


async def confirm_config(service: str, key: str, value: str, reason: str) -> Elicit[Approval]:
    name, k, before, new = await asyncio.to_thread(setting_change, service, key, value)
    default = TUNABLES[name][k].default
    old = before if before is not None else f"the default {default}"
    target = new if new is not None else f"the default {default}"
    return Elicit(
        f"Change {k} on {name} from {old} to {target}? This recreates the {name} container. "
        f"The on-call agent's reason: {reason}",
        Approval,
    )


@tool(mcp, title="Change a setting", annotations=DESTRUCTIVE)
async def update_config(
    ctx: Context,
    service: AppService,
    key: Annotated[str, Field(description="Setting name from get_config, for example PAYMENT_PROVIDER_TIMEOUT_MS.")],
    value: Annotated[str, Field(description="New value, or empty to go back to the default.")],
    reason: Reason,
    approval: Annotated[Approval, Resolve(confirm_config)],
) -> Annotated[CallToolResult, ActionResult]:
    """Change one of an app service's settings (get_config lists them), or reset it to its default
    with an empty value, once a human approves. The service's container is recreated. Versions
    are not settings: to go back to an earlier release, use rollback_service."""
    _approved(approval, f"change {key} on {service}")
    name, k, before, new = await asyncio.to_thread(setting_change, service, key, value)
    default = TUNABLES[name][k].default
    done = f"Set {k} on {name} from {before or 'the default ' + default} to {new or 'the default ' + default}"
    return await _act(ctx, "config", name, lambda: core.set_config(name, k, new, actor=ACTOR, note=reason), done)


def main() -> None:
    # Logs go to stderr: on stdio, stdout carries the protocol.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mcp.run()


if __name__ == "__main__":
    main()
