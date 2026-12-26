"""A fake stack for the orchestrator's tests: three small MCP servers with the real tool names.

The servers answer from a shared World. Gated tools ask for approval through elicitation exactly
like the real infra server, and a fix that matches the world's culprit clears its alerts, so a
whole incident (triage to recovery) runs in a test with a scripted model and no Docker.
"""

# No `from __future__ import annotations`: the fake tools' annotations name local functions
# (Resolve(confirm)), which the SDK must evaluate at registration.
from dataclasses import dataclass, field
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from orchestrator.roles import CHANGES, LOGS, METRICS, RUNBOOKS, TRIAGE_TOOLS

READ_ONLY = ToolAnnotations(read_only_hint=True)
CHANGING = ToolAnnotations(read_only_hint=False, destructive_hint=True)


@dataclass
class World:
    culprit: str = "inventory"
    fix_tool: str = "restart_service"  # the call that clears the alerts
    firing: bool = True
    answers: dict[str, str] = field(default_factory=dict)  # tool -> text, for read-only tools
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    actions: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def alerts(self) -> dict[str, Any]:
        if not self.firing:
            return {"alerts": []}
        return {"alerts": [{"name": "HighErrorRate", "state": "firing", "service": self.culprit, "labels": {}}]}


class Approval(BaseModel):
    approve: bool = Field(description="Approve this action?")


def _read_tool(server: MCPServer, world: World, name: str) -> None:
    async def fn(service: str = "", query: str = "", minutes: int = 10, contains: str = "") -> CallToolResult:
        args = {k: v for k, v in {"service": service, "query": query, "contains": contains}.items() if v}
        world.calls.append((name, args))
        if name == "get_alerts":
            data = world.alerts()
            text = "no alerts" if not data["alerts"] else f"FIRING HighErrorRate service={world.culprit}"
            return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)
        return CallToolResult(content=[TextContent(type="text", text=world.answers.get(name, f"{name}: nothing unusual"))])

    server.tool(name=name, description=f"fake {name}", annotations=READ_ONLY)(fn)


def make_servers(world: World) -> dict[str, MCPServer]:
    obs, infra, runbooks = MCPServer("observability"), MCPServer("infra"), MCPServer("runbooks")
    names = set(TRIAGE_TOOLS) | set(METRICS.tools) | set(LOGS.tools)
    for name in sorted(names - {"container_logs"}):
        _read_tool(obs, world, name)
    for name in sorted(set(CHANGES.tools) | {"container_logs"}):
        _read_tool(infra, world, name)
    for name in RUNBOOKS.tools:
        _read_tool(runbooks, world, name)

    async def confirm(service: str, reason: str) -> Elicit[Approval]:
        return Elicit(f"Act on {service}? Reason: {reason}", Approval)

    def act(tool: str, service: str, **extra: Any) -> CallToolResult:
        world.actions.append((tool, {"service": service, **extra}))
        if tool == world.fix_tool and service == world.culprit:
            world.firing = False
        return CallToolResult(content=[TextContent(type="text", text=f"{tool} {service}: done")])

    def check(approval: Approval) -> None:
        if not approval.approve:
            raise ToolError("Not done: the human did not approve.")

    @infra.tool(name="restart_service", description="fake restart", annotations=CHANGING)
    async def restart_service(service: str, reason: str, approval: Annotated[Approval, Resolve(confirm)]) -> CallToolResult:
        check(approval)
        return act("restart_service", service)

    @infra.tool(name="start_service", description="fake start", annotations=CHANGING)
    async def start_service(service: str, reason: str, approval: Annotated[Approval, Resolve(confirm)]) -> CallToolResult:
        check(approval)
        return act("start_service", service)

    @infra.tool(name="rollback_service", description="fake rollback", annotations=CHANGING)
    async def rollback_service(service: str, reason: str, approval: Annotated[Approval, Resolve(confirm)]) -> CallToolResult:
        check(approval)
        return act("rollback_service", service)

    async def confirm_config(service: str, key: str, value: str, reason: str) -> Elicit[Approval]:
        return Elicit(f"Change {key} on {service} to {value or 'the default'}? Reason: {reason}", Approval)

    @infra.tool(name="update_config", description="fake config change", annotations=CHANGING)
    async def update_config(
        service: str, key: str, value: str, reason: str, approval: Annotated[Approval, Resolve(confirm_config)]
    ) -> CallToolResult:
        check(approval)
        return act("update_config", service, key=key, value=value)

    return {"observability": obs, "infra": infra, "runbooks": runbooks}
