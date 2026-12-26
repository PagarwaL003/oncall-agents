"""The agents' only way to touch the system: MCP tools, filtered per agent.

One ToolBox connects to the three MCP servers. Each agent gets a view of it holding only the
tools on its allow-list. The allow-list is enforced here, in code: a model that names a tool it
was not given gets a refusal (recorded in the audit log), never a call. A prompt is not a
security boundary; this is.

Tools that change the stack (not annotated read-only) ask for approval through MCP elicitation.
The ToolBox answers those requests with its Approver: a person at the console, or a fixed policy
in evals. The approver sees which agent asked, the exact call and the server's own description.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp import Client
from mcp.types import ElicitResult, TextContent

from .audit import AuditLog
from .llm import ToolCall, ToolSpec
from .tracing import Tracer

MAX_CHARS = 4000  # longer answers are cut: small local models have small context windows


@dataclass(frozen=True)
class ApprovalRequest:
    agent: str
    tool: str
    args: dict[str, Any]
    message: str  # the server's own description of what it is about to do


Approver = Callable[[ApprovalRequest], Awaitable[bool]]


async def deny_all(request: ApprovalRequest) -> bool:
    return False


async def console_approver(request: ApprovalRequest) -> bool:
    """Ask the person at the terminal. Anything but "yes" is a no."""
    print("\n" + "=" * 70)
    print(f"APPROVAL NEEDED: the {request.agent} wants to run {request.tool}({json.dumps(request.args)})")
    print(f"The server says: {request.message}")
    answer = await asyncio.to_thread(input, "Type yes to approve, anything else to refuse: ")
    return answer.strip().lower() == "yes"


@dataclass
class Outcome:
    text: str
    is_error: bool = False
    refused: bool = False
    structured: dict[str, Any] | None = None
    approved: bool | None = None  # for changing calls: the approver's answer, if it was asked


def in_process_servers() -> dict[str, Any]:
    """The three MCP servers, in this process, configured from the environment."""
    from mcp_servers.infra.server import mcp as infra
    from mcp_servers.runbooks.server import mcp as runbooks
    from oncall_observability.server import create_server

    return {"observability": create_server(), "infra": infra, "runbooks": runbooks}


class ToolBox:
    def __init__(self, approver: Approver, audit: AuditLog, tracer: Tracer, max_chars: int = MAX_CHARS):
        self.approver = approver
        self.audit = audit
        self.tracer = tracer
        self.max_chars = max_chars
        self.clients: dict[str, Client] = {}
        self.server_of: dict[str, str] = {}
        self.specs: dict[str, ToolSpec] = {}
        self.read_only: dict[str, bool] = {}
        # Changing calls run one at a time, so an approval request always belongs to the
        # call in self._changing.
        self._change_lock = asyncio.Lock()
        self._changing: tuple[str, str, dict[str, Any]] | None = None
        self._approved: bool | None = None

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        approver: Approver = deny_all,
        audit: AuditLog | None = None,
        tracer: Tracer | None = None,
        servers: dict[str, Any] | None = None,
        max_chars: int = MAX_CHARS,
    ) -> AsyncIterator[ToolBox]:
        box = cls(approver, audit or AuditLog(None), tracer or Tracer(), max_chars)
        async with AsyncExitStack() as stack:
            for name, server in (servers if servers is not None else in_process_servers()).items():
                client = await stack.enter_async_context(Client(server, elicitation_callback=box._on_elicit))
                box.clients[name] = client
                for tool in (await client.list_tools()).tools:
                    if tool.name in box.server_of:
                        raise ValueError(f"tool {tool.name} is offered by both {box.server_of[tool.name]} and {name}")
                    box.server_of[tool.name] = name
                    box.specs[tool.name] = ToolSpec(tool.name, tool.description or "", tool.input_schema)
                    box.read_only[tool.name] = bool(tool.annotations and tool.annotations.read_only_hint)
            yield box

    def read_only_tools(self) -> list[str]:
        return sorted(name for name, ro in self.read_only.items() if ro)

    def for_agent(self, agent: str, allow: Iterable[str]) -> AgentTools:
        allowed = [name for name in allow if name in self.specs]
        unknown = sorted(set(allow) - set(self.specs))
        if unknown:
            raise ValueError(f"{agent}: allow-list names tools no server offers: {', '.join(unknown)}")
        return AgentTools(self, agent, allowed)

    async def _on_elicit(self, context: Any, params: Any) -> ElicitResult:
        if self._changing is None:
            # Only the ToolBox's own changing calls may ask; anything else is refused.
            self.audit.write("approval", "unknown", tool=None, args=None, approved=False, message=params.message)
            return ElicitResult(action="decline")
        agent, tool, args = self._changing
        request = ApprovalRequest(agent, tool, args, params.message)
        with self.tracer.span("approval", agent=agent, tool=tool) as span:
            approved = await self.approver(request)
            span.set(approved=approved)
        self._approved = approved
        self.audit.write("approval", agent, tool=tool, args=args, approved=approved, message=params.message)
        self.tracer.event("approval", agent=agent, tool=tool, args=args, approved=approved)
        if approved:
            return ElicitResult(action="accept", content={"approve": True})
        return ElicitResult(action="decline")

    async def call(self, agent: str, call: ToolCall) -> Outcome:
        server = self.server_of[call.name]
        approved = None
        with self.tracer.span(f"tool {call.name}", agent=agent, tool=call.name, args=call.args, server=server) as span:
            if self.read_only[call.name]:
                result = await self.clients[server].call_tool(call.name, call.args)
            else:
                async with self._change_lock:
                    self._changing, self._approved = (agent, call.name, call.args), None
                    try:
                        result = await self.clients[server].call_tool(call.name, call.args)
                    finally:
                        self._changing, approved = None, self._approved
            text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
            span.set(is_error=bool(result.is_error), chars=len(text))
        self.audit.write(
            "tool_call",
            agent,
            tool=call.name,
            args=call.args,
            read_only=self.read_only[call.name],
            is_error=bool(result.is_error),
            result=text[:500],
        )
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + f"\n[... cut: {len(text) - self.max_chars} more characters. Narrow the query to see less.]"
        return Outcome(text=text, is_error=bool(result.is_error), structured=result.structured_content, approved=approved)


class AgentTools:
    """One agent's view of the ToolBox: only the tools on its allow-list."""

    def __init__(self, box: ToolBox, agent: str, allowed: list[str]):
        self.box = box
        self.agent = agent
        self.allowed = allowed

    @property
    def specs(self) -> list[ToolSpec]:
        return [self.box.specs[name] for name in self.allowed]

    async def call(self, call: ToolCall) -> Outcome:
        if call.name not in self.allowed:
            self.box.audit.write("refused", self.agent, tool=call.name, args=call.args, reason="not on this agent's allow-list")
            self.box.tracer.event("refused", agent=self.agent, tool=call.name, args=call.args)
            return Outcome(
                text=f"Refused: {call.name} is not one of your tools. Your tools are: {', '.join(self.allowed) or 'none'}.",
                is_error=True,
                refused=True,
            )
        try:
            return await self.box.call(self.agent, call)
        except Exception as exc:  # noqa: BLE001 - a broken call must not end the investigation
            return Outcome(text=f"The call failed: {type(exc).__name__}: {exc}", is_error=True)
