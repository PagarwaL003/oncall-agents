"""The oncall MCP server: start, follow, approve or refuse, report (fake stack, scripted model)."""

from __future__ import annotations

import asyncio

import pytest
from mcp import Client
from mcp.types import ElicitResult

from orchestrator.mcp_server import Desk, create_server
from tests.orchestrator_fakes import World, make_servers
from tests.test_orchestrator import scripted

pytestmark = pytest.mark.anyio


def text(result) -> str:
    return "\n".join(b.text for b in result.content if hasattr(b, "text"))


def desk_for(tmp_path, world: World, **kwargs) -> Desk:
    return Desk(llm_factory=lambda model: scripted(), model="scripted", root=tmp_path,
                servers_factory=lambda: make_servers(world), **kwargs)


async def wait_for(client: Client, incident_id: str, needle: str, tries: int = 60) -> str:
    for _ in range(tries):
        out = text(await client.call_tool("investigation_status", {"incident_id": incident_id}))
        if needle in out:
            return out
        await asyncio.sleep(0.1)
    raise AssertionError(f"never saw {needle!r}; last status:\n{out}")


def started_id(result) -> str:
    return text(result).split("Started incident ")[1].split(" ")[0]


async def test_the_person_approves_through_their_client_and_the_fix_lands(tmp_path):
    world = World()
    questions = []

    async def person(context, params):
        questions.append(params.message)
        return ElicitResult(action="accept", content={"approve": True})

    desk = desk_for(tmp_path, world)
    async with Client(create_server(desk), elicitation_callback=person) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {
            "start_investigation", "investigation_status", "watch_investigation", "approve_fix",
            "refuse_fix", "get_incident_report", "list_incidents",
        }
        assert "approval" not in tools["approve_fix"].input_schema.get("properties", {})  # the model cannot fill it in
        incident_id = started_id(await client.call_tool("start_investigation", {"what_is_wrong": "checkout fails"}))
        status = await wait_for(client, incident_id, "WAITING FOR APPROVAL")
        assert "restart_service" in status and "inventory" in status
        out = await client.call_tool("approve_fix", {"incident_id": incident_id})
        assert "approved" in text(out)
        await wait_for(client, incident_id, "resolved")
        await desk.tasks[incident_id]
        report = text(await client.call_tool("get_incident_report", {"incident_id": incident_id}))
        listing = text(await client.call_tool("list_incidents", {}))
    assert world.actions == [("restart_service", {"service": "inventory"})]
    assert len(questions) == 1 and "restart_service" in questions[0]
    assert "Root cause: inventory (resource_exhaustion)" in report and "report.html" in report
    assert (tmp_path / incident_id / "report.html").exists() and (tmp_path / "index.html").exists()
    assert incident_id in listing


async def test_a_client_that_cannot_ask_the_person_cannot_approve(tmp_path):
    world = World()

    async def no_person(context, params):
        return ElicitResult(action="decline")

    desk = desk_for(tmp_path, world)
    async with Client(create_server(desk), elicitation_callback=no_person) as client:
        incident_id = started_id(await client.call_tool("start_investigation", {}))
        await wait_for(client, incident_id, "WAITING FOR APPROVAL")
        out = await client.call_tool("approve_fix", {"incident_id": incident_id})
        assert out.is_error
        # Still waiting: a failed approval is not a refusal. Refusing needs no confirmation.
        await wait_for(client, incident_id, "WAITING FOR APPROVAL")
        assert "Refused" in text(await client.call_tool("refuse_fix", {"incident_id": incident_id}))
        await desk.tasks[incident_id]
        status = text(await client.call_tool("investigation_status", {"incident_id": incident_id}))
    assert world.actions == [] and "refused" in status


async def test_unanswered_requests_are_refused_after_the_timeout(tmp_path):
    world = World()
    desk = desk_for(tmp_path, world, approval_timeout_s=0.3)
    async with Client(create_server(desk)) as client:
        incident_id = started_id(await client.call_tool("start_investigation", {}))
        await asyncio.wait_for(desk.tasks[incident_id], 20)
        status = text(await client.call_tool("investigation_status", {"incident_id": incident_id}))
    assert world.actions == [] and "refused" in status


async def test_watch_streams_progress_and_errors_name_the_problem(tmp_path):
    world = World()
    desk = desk_for(tmp_path, world)
    seen = []

    async def on_progress(progress, total, message):
        seen.append(message)

    async with Client(create_server(desk)) as client:
        incident_id = started_id(await client.call_tool("start_investigation", {"allow_fix": False}))
        out = await client.call_tool("watch_investigation", {"incident_id": incident_id, "seconds": 30}, progress_callback=on_progress)
        await desk.tasks[incident_id]
        missing = await client.call_tool("investigation_status", {"incident_id": "nope"})
        not_waiting = await client.call_tool("refuse_fix", {"incident_id": incident_id})
    assert any("triage" in m for m in seen) and "Incident" in text(out)
    assert missing.is_error and "No incident" in text(missing)
    assert not_waiting.is_error and "not waiting" in text(not_waiting)
    assert world.actions == []
