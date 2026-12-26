"""oncall: the on-call team as an MCP server, so Claude Code or Claude Desktop can call it in.

Investigations take minutes, longer than one tool call should block, and MCP has no background-task
primitive. So: `start_investigation` returns an incident id at once and the team works in the
background; `investigation_status` and `watch_investigation` (which streams progress
notifications) follow it; `get_incident_report` gives the outcome.

A fix needs a human. When the team wants to change the stack, the investigation pauses and its
status says what it wants to run. `approve_fix` asks the human directly through elicitation (the
client's own confirm dialog), never through the calling model: the assistant can relay the
request, but it cannot say yes for you. A client without elicitation cannot approve at all;
`refuse_fix` needs no confirmation, because saying no is always safe. An unanswered request is
refused after 15 minutes.
"""

# No `from __future__ import annotations`: approve_fix's annotation names the local confirm_fix,
# which the SDK must evaluate when the tool is registered.
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .llm import LLM, make_llm
from .report import write_report
from .state import INCIDENTS_DIR, Incident, list_incidents
from .team import open_incident, run_incident
from .toolbox import ApprovalRequest

log = logging.getLogger("oncall.mcp")

APPROVAL_TIMEOUT_S = 900
READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
STARTS_WORK = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)

INSTRUCTIONS = """The AI on-call team for the demo shop. Start an investigation when something is wrong
(alerts are firing or a user reported a problem), then follow it with watch_investigation or
investigation_status. If it pauses for approval, show the person the exact action and let them
decide: approve_fix asks them directly; never claim they approved. Finish with get_incident_report."""

IncidentId = Annotated[str, Field(description="The incident id start_investigation returned, for example 20261225T072237Z-24a3.")]


class Approval(BaseModel):
    approve: bool = Field(description="Approve this change to the system?")


@dataclass
class Pending:
    request: ApprovalRequest
    answer: asyncio.Future[bool]


class Desk:
    """The investigations this server process is running, and their open approval requests."""

    def __init__(
        self,
        llm_factory: Callable[[str], LLM] = make_llm,
        model: str = "ollama:qwen2.5:3b",
        root: Path = INCIDENTS_DIR,
        servers_factory: Callable[[], dict[str, Any]] | None = None,
        otlp_endpoint: str | None = None,
        approval_timeout_s: float = APPROVAL_TIMEOUT_S,
    ):
        self.llm_factory = llm_factory
        self.model = model
        self.root = root
        self.servers_factory = servers_factory
        self.otlp_endpoint = otlp_endpoint
        self.approval_timeout_s = approval_timeout_s
        self.tasks: dict[str, asyncio.Task] = {}
        self.pending: dict[str, Pending] = {}

    def approver_for(self, incident_id: str):
        async def approve(request: ApprovalRequest) -> bool:
            future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self.pending[incident_id] = Pending(request, future)
            try:
                return await asyncio.wait_for(future, self.approval_timeout_s)
            except TimeoutError:
                return False
            finally:
                self.pending.pop(incident_id, None)

        return approve

    def start(self, mode: str, note: str | None, fix: bool) -> Incident:
        incident = open_incident(mode, self.model, note=note, root=self.root)
        llm = self.llm_factory(self.model)

        async def work() -> None:
            try:
                await run_incident(
                    incident, llm, approver=self.approver_for(incident.id), fix=fix,
                    otlp_endpoint=self.otlp_endpoint,
                    servers=self.servers_factory() if self.servers_factory else None,
                )
                write_report(incident)
            except Exception:  # noqa: BLE001 - the state records the error
                log.exception("incident %s failed", incident.id)

        self.tasks[incident.id] = asyncio.create_task(work(), name=f"incident {incident.id}")
        return incident

    def load(self, incident_id: str) -> Incident:
        try:
            return Incident.load(incident_id.strip(), self.root)
        except FileNotFoundError:
            raise ToolError(f"No incident {incident_id!r}. list_incidents shows the recent ones.") from None

    def running(self, incident_id: str) -> bool:
        task = self.tasks.get(incident_id)
        return task is not None and not task.done()

    def describe(self, incident: Incident, last: int = 12) -> str:
        state = "running" if self.running(incident.id) else "not running in this server"
        if incident.finished_at:
            state = "finished"
        lines = [f"Incident {incident.id} ({incident.mode}): {incident.status}, {state}."]
        if pending := self.pending.get(incident.id):
            r = pending.request
            lines += [
                "",
                f"WAITING FOR APPROVAL: the {r.agent} wants to run {r.tool}({r.args}).",
                f"The system says: {r.message}",
                "Show this to the person. approve_fix asks them to confirm; refuse_fix says no.",
            ]
        if incident.progress:
            lines += ["", "Progress:"] + [f"  {p}" for p in incident.progress[-last:]]
        return "\n".join(lines)


def create_server(desk: Desk | None = None) -> MCPServer:
    desk = desk or Desk()
    mcp = MCPServer("oncall", instructions=INSTRUCTIONS)

    @mcp.tool(title="Start an investigation", annotations=STARTS_WORK)
    async def start_investigation(
        what_is_wrong: Annotated[str, Field(description="What was reported, in a sentence. Empty to investigate whatever alerts are firing.")] = "",
        mode: Annotated[Literal["team", "solo"], Field(description="team: a commander and four specialists (default); solo: one agent.")] = "team",
        allow_fix: Annotated[bool, Field(description="Let the team propose a fix for a human to approve. False: diagnose only.")] = True,
    ) -> str:
        """Call in the on-call team. It reads the alerts, investigates through the observability,
        infrastructure and runbook tools, and finds the root cause; any change to the system waits
        for a human's approval. Returns at once with an incident id: follow it with
        watch_investigation or investigation_status."""
        incident = desk.start(mode, what_is_wrong.strip() or None, allow_fix)
        return (
            f"Started incident {incident.id} ({mode}, {desk.model}). It usually takes a few minutes. "
            f"Follow it with watch_investigation(incident_id='{incident.id}')."
        )

    @mcp.tool(title="Investigation status", annotations=READ_ONLY)
    async def investigation_status(incident_id: IncidentId) -> str:
        """Where an investigation stands: its status, latest progress, and any fix waiting for
        approval."""
        return desk.describe(desk.load(incident_id))

    @mcp.tool(title="Watch an investigation", annotations=READ_ONLY)
    async def watch_investigation(
        ctx: Context,
        incident_id: IncidentId,
        seconds: Annotated[int, Field(ge=5, le=120, description="How long to wait for news, 5 to 120 seconds.")] = 60,
    ) -> str:
        """Wait for news from an investigation, sending each progress step as it happens. Returns
        when it finishes, when it needs an approval, or after `seconds`."""
        incident = desk.load(incident_id)
        seen = len(incident.progress)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while loop.time() < deadline:
            incident = desk.load(incident_id)
            for i, line in enumerate(incident.progress[seen:], start=seen + 1):
                await ctx.report_progress(i, message=line)
            seen = len(incident.progress)
            if incident.finished_at or incident.id in desk.pending or not desk.running(incident.id):
                break
            await asyncio.sleep(1)
        return desk.describe(desk.load(incident_id))

    async def confirm_fix(incident_id: str) -> Elicit[Approval]:
        pending = desk.pending.get(incident_id.strip())
        if pending is None:
            raise ToolError(f"Incident {incident_id} is not waiting for an approval.")
        r = pending.request
        return Elicit(f"The on-call team wants to run {r.tool} {r.args}. {r.message} Approve?", Approval)

    @mcp.tool(title="Approve the proposed fix", annotations=DESTRUCTIVE)
    async def approve_fix(incident_id: IncidentId, approval: Annotated[Approval, Resolve(confirm_fix)]) -> str:
        """Answer an investigation's request to change the system. The person is asked directly to
        confirm; their answer, not yours, decides."""
        pending = desk.pending.get(incident_id.strip())
        if pending is None or pending.answer.done():
            raise ToolError(f"Incident {incident_id} is not waiting for an approval.")
        pending.answer.set_result(bool(approval.approve))
        verdict = "approved" if approval.approve else "refused"
        return f"The person {verdict} it. Follow the outcome with watch_investigation(incident_id='{incident_id}')."

    @mcp.tool(title="Refuse the proposed fix", annotations=STARTS_WORK)
    async def refuse_fix(incident_id: IncidentId) -> str:
        """Refuse an investigation's request to change the system. Nothing is changed; the team
        reports what it found."""
        pending = desk.pending.get(incident_id.strip())
        if pending is None or pending.answer.done():
            raise ToolError(f"Incident {incident_id} is not waiting for an approval.")
        pending.answer.set_result(False)
        return "Refused. Nothing was changed."

    @mcp.tool(title="Incident report", annotations=READ_ONLY)
    async def get_incident_report(incident_id: IncidentId) -> str:
        """The outcome of an investigation: root cause, evidence, the fix and whether it worked,
        and the postmortem. Also writes the incident's web page and gives its path."""
        incident = desk.load(incident_id)
        d = incident.diagnosis or {}
        rc, fix = d.get("root_cause", {}), d.get("remediation", {})
        lines = [
            desk.describe(incident, last=0),
            "",
            f"Root cause: {rc.get('service', 'not yet known')} ({rc.get('category', '?')}): {rc.get('summary', '')}",
            f"Confidence: {d.get('confidence', '?')}",
            *[f"  - {e}" for e in d.get("evidence", [])],
            f"Proposed fix: {fix.get('action', '?')} {fix.get('service', '')} {fix.get('key') or ''}".rstrip(),
        ]
        if incident.remediation:
            lines.append(f"Fix outcome: {incident.remediation}")
        if incident.recovery:
            lines.append(f"Recovery: {incident.recovery}")
        if incident.postmortem:
            lines += ["", incident.postmortem]
        lines += ["", f"Incident page: {write_report(incident)}"]
        return "\n".join(lines)

    @mcp.tool(name="list_incidents", title="Recent incidents", annotations=READ_ONLY)
    async def list_incidents_tool(
        limit: Annotated[int, Field(ge=1, le=50, description="How many, newest first.")] = 10,
    ) -> str:
        """The most recent incidents the team handled, newest first."""
        rows = []
        for inc in list_incidents(desk.root)[:limit]:
            rc = (inc.diagnosis or {}).get("root_cause", {})
            rows.append(f"{inc.id}  {inc.mode}  {inc.status}  {rc.get('service', '-')}  {rc.get('category', '-')}")
        return "\n".join(rows) or "No incidents yet."
    return mcp


def main() -> None:
    import os

    logging.basicConfig(level=logging.WARNING)  # stderr; stdout carries the protocol
    desk = Desk(
        model=os.environ.get("ONCALL_MODEL", "ollama:qwen2.5:3b"),
        otlp_endpoint=os.environ.get("ONCALL_OTLP", "http://127.0.0.1:4318") or None,
    )
    create_server(desk).run()


if __name__ == "__main__":
    main()
