"""MCP server for runbooks and past incident postmortems.

Tools search and read them and save new postmortems. Resources expose every document by URI, for
clients that let a person attach documents. Prompts give a host a ready-made triage and postmortem
workflow.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field, StringConstraints

from ..common import result, tool
from . import library
from .search import Index, snippet

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)

INSTRUCTIONS = (
    "The team's runbooks (one per alert, one per service) and the postmortems of past incidents. "
    "get_alerts on the observability server names each alert's runbook. Search with search_runbooks, "
    "read with get_runbook and get_postmortem, and record a resolved incident with save_postmortem."
)

mcp = MCPServer("oncall-runbooks", version="0.1.0", instructions=INSTRUCTIONS)


class Hit(BaseModel):
    name: str
    kind: str
    title: str
    section: str
    score: float
    snippet: str


class SearchResults(BaseModel):
    query: str
    hits: list[Hit]


class Document(BaseModel):
    name: str
    kind: str
    title: str
    text: str
    meta: dict[str, str] = {}


class Incident(BaseModel):
    id: str
    date: str
    title: str
    services: list[str]
    severity: str
    summary: str


class IncidentList(BaseModel):
    incidents: list[Incident]


class SavedPostmortem(BaseModel):
    id: str


def _lookup(name: str, kind: str) -> tuple[library.Doc | None, list[library.Doc]]:
    wanted = library.canonical(name)
    docs = [d for d in library.load() if d.kind == kind]
    return next((d for d in docs if d.name == wanted), None), docs


def _missing(name: str, kind: str, docs: list[library.Doc]) -> str:
    return f"No {kind} named '{name}'. Available: {', '.join(d.name for d in docs) or 'none'}."


def _document(doc: library.Doc) -> CallToolResult:
    return result(doc.text, Document(name=doc.name, kind=doc.kind, title=doc.title, text=doc.text, meta=doc.meta))


def _summary_line(doc: library.Doc) -> str:
    summary = next((s.text for s in library.sections(doc) if s.heading.lower() == "summary"), "")
    flat = " ".join(summary.split())
    first = re.split(r"(?<=\.)\s", flat, maxsplit=1)[0]
    return first[:200]


@tool(mcp, title="Search runbooks", annotations=READ_ONLY)
def search_runbooks(
    query: Annotated[str, Field(description="Words to look for: a symptom, an error message, a service or an alert.")],
    limit: Annotated[int, Field(ge=1, le=10, description="Most sections to return, 1 to 10.")] = 5,
) -> Annotated[CallToolResult, SearchResults]:
    """Search the runbooks and past incident postmortems for a symptom, error message, service or
    alert. Returns the best matching sections with a snippet; read a whole document with
    get_runbook or get_postmortem. Use it to learn whether a problem happened before and what
    fixed it."""
    if not query.strip():
        raise ToolError("Give some words to search for, for example: pool timeout inventory")
    index = Index(library.load())
    hits = [
        Hit(
            name=s.doc.name,
            kind=s.doc.kind,
            title=s.doc.title,
            section=s.heading,
            score=round(score, 2),
            snippet=snippet(s.text, query),
        )
        for score, s in index.search(query, limit)
    ]
    report = SearchResults(query=query, hits=hits)
    if not hits:
        return result(f"Nothing in the runbooks or postmortems matches '{query}'.", report)
    lines = [f"Best matches for '{query}':"]
    for h in hits:
        reader = "get_postmortem" if h.kind == "postmortem" else "get_runbook"
        lines.append(f"- {h.kind} '{h.name}', section '{h.section}' (score {h.score}; read it with {reader})")
        lines.append(f"  {h.snippet}")
    return result("\n".join(lines), report)


@tool(mcp, title="Read a runbook", annotations=READ_ONLY)
def get_runbook(
    name: Annotated[
        str,
        Field(description="Runbook name: an alert's (high-error-rate, or the alert name HighErrorRate) or a service's (payments)."),
    ],
) -> Annotated[CallToolResult, Document]:
    """Read one runbook in full: an alert's (what it means, first steps, common causes, safe
    fixes) or a service's (what it does, its dependencies and settings, safe actions)."""
    doc, docs = _lookup(name, "runbook")
    if doc is None:
        raise ToolError(_missing(name, "runbook", docs))
    return _document(doc)


@tool(mcp, title="Past incidents", annotations=READ_ONLY)
def list_incidents(
    limit: Annotated[int, Field(ge=1, le=50, description="Most incidents to list, 1 to 50.")] = 10,
) -> Annotated[CallToolResult, IncidentList]:
    """List past incidents from their postmortems, newest first: date, id, title, services,
    severity and the first sentence of the summary. Use it to find a past incident's id."""
    posts = sorted(
        (d for d in library.load() if d.kind == "postmortem"), key=lambda d: d.meta.get("date", d.name), reverse=True
    )[:limit]
    incidents = [
        Incident(
            id=d.name,
            date=d.meta.get("date", "?"),
            title=d.title,
            services=[s.strip() for s in d.meta.get("services", "").split(",") if s.strip()],
            severity=d.meta.get("severity", "?"),
            summary=_summary_line(d),
        )
        for d in posts
    ]
    report = IncidentList(incidents=incidents)
    if not incidents:
        return result("No postmortems yet.", report)
    lines = [f"{len(incidents)} past incidents, newest first:"]
    for i in incidents:
        lines.append(f"- {i.date} {i.id} ({i.severity}; {', '.join(i.services)}): {i.title}. {i.summary}")
    return result("\n".join(lines), report)


@tool(mcp, title="Read a postmortem", annotations=READ_ONLY)
def get_postmortem(
    incident_id: Annotated[str, Field(description="Postmortem id from list_incidents or search_runbooks.")],
) -> Annotated[CallToolResult, Document]:
    """Read the postmortem of a past incident in full: summary, timeline, root cause, what was
    done and the lessons. This only reads; to write one, use save_postmortem."""
    doc, docs = _lookup(incident_id, "postmortem")
    if doc is None:
        raise ToolError(_missing(incident_id, "postmortem", docs))
    return _document(doc)


@tool(mcp, title="Save a postmortem", annotations=WRITES)
def save_postmortem(
    title: Annotated[str, StringConstraints(strip_whitespace=True), Field(min_length=5, max_length=120, description="One line about what users saw.")],
    services: Annotated[list[str], Field(min_length=1, max_length=10, description="Services involved, e.g. ['orders'].")],
    severity: Annotated[
        Literal["minor", "major", "critical"],
        Field(description="minor: degraded; major: a feature was down; critical: the shop was down."),
    ],
    summary: Annotated[str, StringConstraints(strip_whitespace=True), Field(min_length=20, max_length=2000, description="What happened, impact and duration.")],
    timeline: Annotated[str, Field(max_length=4000, description="UTC times and events, one per line.")],
    root_cause: Annotated[str, StringConstraints(strip_whitespace=True), Field(min_length=10, max_length=2000, description="Why it happened, with the evidence.")],
    remediation: Annotated[str, Field(max_length=2000, description="What was done to fix it.")],
    lessons: Annotated[str, Field(max_length=2000, description="What to change so it does not happen again.")],
) -> Annotated[CallToolResult, SavedPostmortem]:
    """Write up a resolved incident: save its postmortem so later investigations can find it,
    from what the on-call engineer tells you happened. Keep it blameless: write about systems and
    decisions, not people."""
    names = [s.strip() for s in services if s.strip()]
    if not names:
        raise ToolError("Name at least one service.")
    path = library.save_postmortem(
        title.strip(), names, severity, summary, timeline, root_cause, remediation, lessons
    )
    return result(f"Saved postmortem {path.stem}. Read it with get_postmortem.", SavedPostmortem(id=path.stem))


@mcp.resource(
    "runbook://{name}",
    title="Runbook",
    description="A runbook by name, for example runbook://high-error-rate",
    mime_type="text/markdown",
)
def runbook_resource(name: str) -> str:
    doc, docs = _lookup(name, "runbook")
    if doc is None:
        raise ResourceNotFoundError(_missing(name, "runbook", docs))
    return doc.text


@mcp.resource(
    "postmortem://{incident_id}",
    title="Postmortem",
    description="A past incident's postmortem by id",
    mime_type="text/markdown",
)
def postmortem_resource(incident_id: str) -> str:
    doc, docs = _lookup(incident_id, "postmortem")
    if doc is None:
        raise ResourceNotFoundError(_missing(incident_id, "postmortem", docs))
    return doc.text


@mcp.resource("runbooks://index", title="Runbook index", mime_type="text/markdown")
def index_resource() -> str:
    """Every runbook and postmortem, with its URI."""
    lines = ["# Runbooks and postmortems", ""]
    for d in library.load():
        scheme = "postmortem" if d.kind == "postmortem" else "runbook"
        lines.append(f"- {d.title}: {scheme}://{d.name} ({d.category})")
    return "\n".join(lines)


@mcp.prompt(title="Triage an alert")
def triage(alert: str, service: str = "") -> str:
    """Investigate a firing alert step by step with the observability, infra and runbooks tools."""
    target = f" on {service}" if service else ""
    return (
        f"The alert {alert}{target} is firing. Investigate it as the on-call engineer:\n"
        "1. Read the alert's runbook (get_runbook) and list every firing alert (get_alerts).\n"
        "2. Find the source: service_overview, then service_health on the suspects.\n"
        "3. Follow failing or slow requests to where they break (find_traces) and read the errors "
        "(top_error_patterns).\n"
        "4. Check what changed (recent_changes) and the state of the containers (list_containers).\n"
        "5. State the root cause with the evidence for it, and the fix you propose. Change nothing "
        "until a human approves."
    )


@mcp.prompt(title="Write a postmortem")
def write_postmortem(incident: str) -> str:
    """Turn notes about a resolved incident into a blameless postmortem, then save it."""
    return (
        "Write a blameless postmortem of this resolved incident:\n\n"
        f"{incident}\n\n"
        "Cover what users saw and for how long, a timeline in UTC, the root cause and its evidence, "
        "what was done, and lessons that would prevent it or shorten it next time. Write about "
        "systems and decisions, not people. Then save it with save_postmortem."
    )


def main() -> None:
    # Logs go to stderr: on stdio, stdout carries the protocol.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    mcp.run()


if __name__ == "__main__":
    main()
