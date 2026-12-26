"""The orchestrator, end to end, against fake MCP servers and a scripted model (no Docker, no Ollama)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

from orchestrator import team
from orchestrator.agent import extract_json, fit, run_agent
from orchestrator.audit import AuditLog, verify
from orchestrator.llm import AnthropicLLM, Message, OllamaLLM, Reply, ScriptedLLM, ToolCall, ToolSpec, calls_in_text
from orchestrator.state import Incident, list_incidents
from orchestrator.toolbox import ApprovalRequest, ToolBox, deny_all
from orchestrator.tracing import Tracer
from tests.orchestrator_fakes import World, make_servers

pytestmark = pytest.mark.anyio

GOOD_DIAGNOSIS = {
    "root_cause": {"service": "inventory", "category": "resource_exhaustion", "summary": "pool leak"},
    "evidence": ["pool 5 of 5"],
    "remediation": {"action": "restart", "service": "inventory", "reason": "free the leaked connections"},
    "confidence": 0.8,
}


async def approve_all(request: ApprovalRequest) -> bool:
    return True


def scripted(diagnosis: dict[str, Any] = GOOD_DIAGNOSIS, *, culprit: str = "inventory") -> ScriptedLLM:
    """A model that plays every role by the book: one tool call, then findings."""

    def script(messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Reply:
        system, task = messages[0]["content"], messages[1]["content"]
        last = messages[-1]["content"]
        if "incident commander" in system:
            if "postmortem" in task:
                return Reply(json.dumps({"summary": "Inventory leaked connections; a restart fixed it.", "follow_ups": ["fix the leak"]}))
            if "specialists report" in task:
                return Reply(json.dumps(diagnosis))
            return Reply(json.dumps({"suspects": [culprit], "metrics": "m", "logs": "l", "changes": "c", "runbooks": "r"}))
        used_tools = any(m["role"] == "tool" for m in messages)
        if tools and not used_tools:
            return Reply("", [ToolCall("1", tools[0].name, {"service": culprit})])
        if "working alone" in system:
            return Reply(json.dumps(diagnosis))
        if "Reply with only the JSON" in last or "JSON object" in last or used_tools or not tools:
            return Reply(json.dumps({"summary": f"{culprit} is failing", "evidence": ["e"], "suspect": culprit, "cause": "leak", "confidence": 0.7}))
        return Reply("thinking")

    return ScriptedLLM(script)


# -- small pieces ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('Here you go:\n```json\n{"a": {"b": 2}}\n```', {"a": {"b": 2}}),
        ("no json at all", None),
        ('{broken, then {"ok": true}', {"ok": True}),
        ("[1, 2]", None),
    ],
)
def test_extract_json(text, expected):
    assert extract_json(text) == expected


def test_tool_calls_written_as_text_are_recognised_only_for_offered_tools():
    tools = [ToolSpec("service_health", "", {})]
    assert calls_in_text('{"name": "service_health", "parameters": {"service": "orders"}}', tools) == [
        ToolCall("text-0", "service_health", {"service": "orders"})
    ]
    assert calls_in_text('{"name": "restart_service", "parameters": {"service": "orders"}}', tools) == []
    assert calls_in_text('{"summary": "done"}', tools) == []
    assert calls_in_text('{"name": "service_health", "arguments": "{\\"service\\": \\"x\\"}"}', tools)[0].args == {"service": "x"}


def test_fit_shortens_old_tool_answers_but_never_the_prompt_or_the_latest_answer():
    messages = [
        {"role": "system", "content": "S" * 1000},
        {"role": "user", "content": "T" * 1000},
        {"role": "tool", "name": "a", "tool_call_id": "1", "content": "A" * 5000},
        {"role": "tool", "name": "b", "tool_call_id": "2", "content": "B" * 5000},
    ]
    assert fit(messages, 4000) == 1
    assert messages[0]["content"] == "S" * 1000 and messages[1]["content"] == "T" * 1000
    assert messages[2]["content"].startswith("A" * 400) and "shortened" in messages[2]["content"]
    assert messages[3]["content"] == "B" * 5000


def test_ollama_messages_use_tool_name():
    out = OllamaLLM.to_ollama(
        [
            {"role": "assistant", "content": "", "tool_calls": [ToolCall("1", "get_alerts", {})]},
            {"role": "tool", "tool_call_id": "1", "name": "get_alerts", "content": "none"},
        ]
    )
    assert out == [
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_alerts", "arguments": {}}}]},
        {"role": "tool", "tool_name": "get_alerts", "content": "none"},
    ]


def test_anthropic_messages_group_tool_results_into_one_user_turn():
    system, out = AnthropicLLM.to_anthropic(
        [
            {"role": "system", "content": "be careful"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [ToolCall("a", "x", {}), ToolCall("b", "y", {"k": 1})]},
            {"role": "tool", "tool_call_id": "a", "name": "x", "content": "1"},
            {"role": "tool", "tool_call_id": "b", "name": "y", "content": "2"},
        ]
    )
    assert system == "be careful"
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert [b["tool_use_id"] for b in out[2]["content"]] == ["a", "b"]
    assert out[1]["content"][1] == {"type": "tool_use", "id": "b", "name": "y", "input": {"k": 1}}


@pytest.mark.parametrize(
    ("fix", "expected"),
    [
        ({"action": "rollback", "service": "orders"}, ("rollback_service", {"service": "orders"})),
        ({"action": "revert_config", "service": "payments", "key": "PAYMENT_PROVIDER_TIMEOUT_MS"},
         ("update_config", {"service": "payments", "key": "PAYMENT_PROVIDER_TIMEOUT_MS", "value": ""})),
        ({"action": "set_config", "service": "payments", "key": "x", "value": "3000"},
         ("update_config", {"service": "payments", "key": "X", "value": "3000"})),
        ({"action": "restart", "service": "inventory"}, ("restart_service", {"service": "inventory"})),
        ({"action": "start", "service": "redis"}, ("start_service", {"service": "redis"})),
        ({"action": "escalate", "service": "payment-provider"}, None),
        ({"action": "none"}, None),
    ],
)
def test_fix_call_maps_each_action_to_one_tool(fix, expected):
    d = team.normalize_diagnosis({"root_cause": {"service": "inventory"}, "remediation": {**fix, "reason": "r"}, "confidence": 0.9})
    call = team.fix_call(d)
    if expected is None:
        assert call is None
    else:
        tool, args = expected
        assert call.name == tool
        assert {k: v for k, v in call.args.items() if k != "reason"} == args


@pytest.mark.parametrize(
    "fix",
    [
        {"action": "restart", "service": "payment-provider"},  # not ours
        {"action": "rollback", "service": "redis"},  # not an app service
        {"action": "restart", "service": "the database"},  # unknown
        {"action": "revert_config", "service": "payments"},  # which setting?
        {"action": "set_config", "service": "payments", "key": "X"},  # to what?
    ],
)
def test_fix_call_refuses_fixes_that_do_not_fit(fix):
    d = team.normalize_diagnosis({"remediation": {**fix, "reason": "r"}, "confidence": 0.9})
    with pytest.raises(team.FixError):
        team.fix_call(d)


def test_normalize_diagnosis_keeps_only_known_names():
    d = team.normalize_diagnosis(
        {"root_cause": {"service": "Payment Provider", "category": "cosmic rays"}, "remediation": {"action": "reboot the world"}, "confidence": "high"}
    )
    assert d["root_cause"]["service"] == "payment-provider"
    assert d["root_cause"]["category"] == "unknown"
    assert d["remediation"]["action"] == "none"
    assert d["confidence"] == 0.0
    nothing = team.normalize_diagnosis({"root_cause": {"service": "none"}, "remediation": {"action": "restart", "service": "redis"}, "confidence": 0.9})
    assert nothing["remediation"]["action"] == "none" and nothing["root_cause"]["category"] == "none"


# -- audit and tracing ----------------------------------------------------------------------


def test_audit_chain_detects_edits_and_removals(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for i in range(3):
        log.write("tool_call", "metrics", tool="service_health", args={"service": str(i)})
    assert verify(path) == []
    lines = path.read_text().splitlines()
    edited = json.loads(lines[1])
    edited["args"]["service"] = "tampered"
    path.write_text("\n".join([lines[0], json.dumps(edited), lines[2]]) + "\n")
    assert any("changed" in p for p in verify(path))
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert any("removed" in p for p in verify(path))
    # Reopening continues the chain.
    path.write_text("\n".join(lines) + "\n")
    AuditLog(path).write("refused", "logs", tool="restart_service")
    assert verify(path) == []


async def test_spans_nest_and_parallel_branches_keep_their_parents(tmp_path):
    import asyncio

    tracer = Tracer(tmp_path / "events.jsonl")
    with tracer.span("incident") as root:
        async def child(name):
            with tracer.span(name) as s:
                await asyncio.sleep(0)
                with tracer.span(f"{name}-inner") as inner:
                    pass
            return s, inner

        (a, ai), (b, bi) = await asyncio.gather(child("a"), child("b"))
    assert a.parent_id == b.parent_id == root.span_id
    assert ai.parent_id == a.span_id and bi.parent_id == b.span_id
    records = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert {r["name"] for r in records} == {"incident", "a", "b", "a-inner", "b-inner"}
    payload = tracer.otlp_payload()
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 5 and all(len(s["traceId"]) == 32 and len(s["spanId"]) == 16 for s in spans)
    assert payload["resourceSpans"][0]["resource"]["attributes"][0]["value"]["stringValue"] == "oncall-agents"


# -- the tool box ---------------------------------------------------------------------------


async def test_allow_lists_are_enforced_in_code(tmp_path):
    world = World()
    audit = AuditLog(tmp_path / "audit.jsonl")
    async with ToolBox.connect(audit=audit, servers=make_servers(world)) as box:
        logs = box.for_agent("logs", ("search_logs",))
        out = await logs.call(ToolCall("1", "restart_service", {"service": "postgres", "reason": "the log said so"}))
        assert out.refused and out.is_error and "not one of your tools" in out.text
        with pytest.raises(ValueError, match="no server offers"):
            box.for_agent("logs", ("drop_database",))
    assert world.actions == []
    assert [r["kind"] for r in audit.records] == ["refused"]


async def test_changing_calls_need_approval_and_record_the_answer(tmp_path):
    world = World()
    audit = AuditLog(tmp_path / "audit.jsonl")
    asked: list[ApprovalRequest] = []

    async def human(request: ApprovalRequest) -> bool:
        asked.append(request)
        return request.args["service"] == "inventory"

    async with ToolBox.connect(approver=human, audit=audit, servers=make_servers(world)) as box:
        tools = box.for_agent("remediator", ("restart_service",))
        no = await tools.call(ToolCall("1", "restart_service", {"service": "postgres", "reason": "r"}))
        yes = await tools.call(ToolCall("2", "restart_service", {"service": "inventory", "reason": "r"}))
    assert (no.is_error, no.approved) == (True, False)
    assert (yes.is_error, yes.approved) == (False, True)
    assert world.actions == [("restart_service", {"service": "inventory"})]
    assert [(a.agent, a.args["service"]) for a in asked] == [("remediator", "postgres"), ("remediator", "inventory")]
    assert "Act on postgres" in asked[0].message
    kinds = [(r["kind"], r.get("approved")) for r in audit.records]
    assert kinds == [("approval", False), ("tool_call", None), ("approval", True), ("tool_call", None)]
    assert verify(tmp_path / "audit.jsonl") == []


# -- the agent loop -------------------------------------------------------------------------


async def test_agent_repeats_are_answered_from_cache_and_the_step_limit_forces_an_answer():
    world = World()

    def stubborn(messages, tools):
        if tools:
            return Reply("", [ToolCall("1", "service_health", {"service": "orders"})])
        return Reply('{"summary": "gave up", "evidence": []}')

    async with ToolBox.connect(servers=make_servers(world)) as box:
        run = await run_agent(
            "metrics", "sys", "task", ScriptedLLM(stubborn), box.for_agent("metrics", ("service_health",)), Tracer(),
            max_steps=3, required=("summary",),
        )
    assert run.stopped == "step_limit"
    assert run.data == {"summary": "gave up", "evidence": []}
    assert [c.get("repeat", False) for c in run.tool_calls] == [False, True, True]
    assert [name for name, _ in world.calls] == ["service_health"]  # the server was asked once


async def test_agent_gets_one_reminder_when_its_answer_has_no_json():
    replies = iter([Reply("the problem is inventory"), Reply('{"summary": "inventory", "evidence": ["x"]}')])
    llm = ScriptedLLM(lambda m, t: next(replies))
    run = await run_agent("logs", "sys", "task", llm, None, Tracer(), required=("summary", "evidence"))
    assert run.stopped == "answered" and run.data["summary"] == "inventory"
    assert "missing" in llm.calls[1][0][-1]["content"]

    stubborn = ScriptedLLM(lambda m, t: Reply("still no json"))
    run = await run_agent("logs", "sys", "task", stubborn, None, Tracer(), required=("summary",))
    assert run.stopped == "no_json" and run.data is None


# -- whole incidents ------------------------------------------------------------------------


async def test_team_handles_an_incident_from_triage_to_recovery(tmp_path):
    world = World()
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(
        incident, scripted(), approver=approve_all, servers=make_servers(world), verify_timeout_s=5,
    )
    assert done.status == "resolved"
    assert done.done == ["triage", "plan", "investigate", "diagnose", "fix", "verify", "postmortem"]
    assert set(done.findings) == {"metrics", "logs", "changes", "runbooks"}
    assert done.diagnosis["root_cause"]["service"] == "inventory"
    assert done.remediation["call"] == {"tool": "restart_service", "args": {"service": "inventory", "reason": "free the leaked connections"}}
    assert world.actions == [("restart_service", {"service": "inventory"})]
    postmortem = (done.dir / "postmortem.md").read_text()
    assert "Inventory leaked connections; a restart fixed it." in postmortem
    assert "Ran `restart_service` on inventory (approved: True, applied: True). The alerts cleared" in postmortem
    assert "- fix the leak" in postmortem
    assert verify(done.dir / "audit.jsonl") == []
    # Each investigator only called its own tools.
    events = [json.loads(line) for line in (done.dir / "events.jsonl").read_text().splitlines()]
    tool_spans = [e for e in events if e.get("name", "").startswith("tool ")]
    from orchestrator.roles import REMEDIATOR_TOOLS, ROLES, TRIAGE_TOOLS, VERIFIER_TOOLS

    allowed = {name: set(role.tools) for name, role in ROLES.items()}
    allowed["commander"] |= set(TRIAGE_TOOLS)
    allowed["remediator"], allowed["verifier"] = set(REMEDIATOR_TOOLS), set(VERIFIER_TOOLS)
    assert tool_spans
    for e in tool_spans:
        assert e["attributes"]["tool"] in allowed[e["attributes"]["agent"]]
    # The saved state loads back.
    again = Incident.load(done.id, tmp_path)
    assert again.status == "resolved" and again.usage()["agents"] == 6
    assert [i.id for i in list_incidents(tmp_path)] == [done.id]


async def test_solo_mode_is_one_agent(tmp_path):
    world = World()
    incident = team.open_incident("solo", "scripted", root=tmp_path)
    done = await team.run_incident(incident, scripted(), approver=approve_all, servers=make_servers(world), verify_timeout_s=5)
    assert done.status == "resolved"
    assert done.done == ["triage", "diagnose", "fix", "verify", "postmortem"]
    assert done.findings == {}


async def test_refused_fix_changes_nothing(tmp_path):
    world = World()
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(incident, scripted(), approver=deny_all, servers=make_servers(world), postmortem=False)
    assert done.status == "refused" and done.remediation["approved"] is False
    assert world.actions == [] and world.firing


async def test_low_confidence_changes_nothing_and_asks_for_a_human(tmp_path):
    world = World()
    unsure = {**GOOD_DIAGNOSIS, "confidence": 0.3}
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(incident, scripted(unsure), approver=approve_all, servers=make_servers(world), postmortem=False)
    assert done.status == "diagnosed" and "below" in done.remediation["error"]
    assert world.actions == []


async def test_escalation_changes_nothing(tmp_path):
    world = World(culprit="payments")
    provider = {
        "root_cause": {"service": "payment-provider", "category": "dependency_latency", "summary": "slow bank"},
        "remediation": {"action": "escalate", "service": "payment-provider", "reason": "theirs"},
        "confidence": 0.9,
    }
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(incident, scripted(provider, culprit="payments"), approver=approve_all, servers=make_servers(world), postmortem=False)
    assert done.status == "escalated" and world.actions == []


async def test_nothing_firing_and_nothing_reported_is_no_incident(tmp_path):
    world = World(firing=False)
    llm = scripted()
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(incident, llm, approver=approve_all, servers=make_servers(world))
    assert done.status == "no_incident" and llm.calls == [] and world.actions == []


async def test_unrecovered_fix_is_reported(tmp_path):
    world = World(fix_tool="rollback_service")  # the restart the team chooses does not help
    incident = team.open_incident("team", "scripted", root=tmp_path)
    done = await team.run_incident(
        incident, scripted(), approver=approve_all, servers=make_servers(world), verify_timeout_s=0.2, postmortem=False,
    )
    assert done.status == "unresolved" and done.recovery["recovered"] is False
    assert done.recovery["still_firing"] == ["HighErrorRate(inventory)"]


async def test_an_interrupted_incident_resumes_without_redoing_finished_work(tmp_path, monkeypatch):
    world = World()
    llm = scripted()
    incident = team.open_incident("team", "scripted", root=tmp_path)

    async def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    monkeypatch.setattr(team, "diagnose", crash)
    with pytest.raises(RuntimeError):
        await team.run_incident(incident, llm, approver=approve_all, servers=make_servers(world))
    saved = Incident.load(incident.id, tmp_path)
    assert saved.status == "failed" and saved.done == ["triage", "plan", "investigate"]
    assert set(saved.findings) == {"metrics", "logs", "changes", "runbooks"}
    calls_before = len(llm.calls)

    monkeypatch.undo()
    done = await team.run_incident(saved, llm, approver=approve_all, servers=make_servers(world), verify_timeout_s=5, postmortem=False)
    assert done.status == "resolved"
    new_systems = [c[0][0]["content"] for c in llm.calls[calls_before:]]
    assert all("incident commander" in s for s in new_systems)  # only the commander ran again


def test_cli_lists_shows_and_checks_an_incident(tmp_path, monkeypatch, capsys):
    import anyio

    from orchestrator import cli, state

    world = World()
    incident = team.open_incident("team", "scripted", root=tmp_path)
    anyio.run(lambda: team.run_incident(incident, scripted(), approver=approve_all, servers=make_servers(world), verify_timeout_s=5))
    monkeypatch.setattr(state, "INCIDENTS_DIR", tmp_path)
    assert cli.main(["list"]) == 0
    assert incident.id in capsys.readouterr().out
    assert cli.main(["show", incident.id]) == 0
    assert "inventory / resource_exhaustion" in capsys.readouterr().out
    assert cli.main(["audit", incident.id]) == 0
    assert "intact" in capsys.readouterr().out


async def test_incident_page_shows_the_outcome_and_escapes_what_agents_wrote(tmp_path):
    from orchestrator.report import markdown, write_report

    world = World(answers={"top_error_patterns": "<script>alert('pwned')</script> QueuePool limit reached"})
    incident = team.open_incident("team", "scripted", note="<b>checkout</b> broken", root=tmp_path)
    done = await team.run_incident(incident, scripted(), approver=approve_all, servers=make_servers(world), verify_timeout_s=5)
    page = write_report(done).read_text(encoding="utf-8")
    assert "resolved" in page and "restart_service" in page and "hash chain intact" in page
    assert "<script>" not in page and "&lt;b&gt;checkout&lt;/b&gt;" in page
    assert "Postmortem" in page and "<h4>Summary</h4>" in page
    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert f"{done.id}/report.html" in index
    assert markdown("# T\n\n- a **b**\n- `c`\n\npara") == "<h3>T</h3>\n<ul><li>a <strong>b</strong></li><li><code>c</code></li></ul>\n<p>para</p>"


def test_loop_clients_make_a_new_client_for_each_event_loop():
    """The agent eval calls asyncio.run() once per incident; a client from a closed loop fails."""
    import asyncio

    from orchestrator.llm import LoopClients

    made = []
    clients = LoopClients(lambda: made.append(object()) or made[-1])

    async def twice():
        return clients.get(), clients.get()

    a1, a2 = asyncio.run(twice())
    (b1, _) = asyncio.run(twice())
    assert a1 is a2
    assert b1 is not a1
    assert len(made) == 2


def test_a_hung_ollama_request_is_retried_then_fails():
    """A request that never comes back must not stall an incident forever."""
    import asyncio
    from types import SimpleNamespace

    import pytest

    from orchestrator.llm import LLMError, LoopClients, OllamaLLM

    def hung_client():
        async def chat(**_):
            await asyncio.sleep(60)

        return SimpleNamespace(chat=chat)

    def answering_client():
        async def chat(**_):
            return SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), prompt_eval_count=1, eval_count=1)

        return SimpleNamespace(chat=chat)

    llm = OllamaLLM(timeout=0.05)
    llm._clients = LoopClients(hung_client)
    with pytest.raises(LLMError, match="no answer within"):
        asyncio.run(llm.chat([{"role": "user", "content": "hi"}], []))

    made = iter([hung_client(), answering_client()])
    llm._clients = LoopClients(lambda: next(made))
    reply = asyncio.run(llm.chat([{"role": "user", "content": "hi"}], []))
    assert reply.text == "ok"


def test_a_model_outage_fails_the_incident_instead_of_diagnosing():
    import asyncio

    import pytest

    from orchestrator.llm import LLMError
    from orchestrator.state import Incident
    from orchestrator.team import diagnose
    from orchestrator.tracing import Tracer

    class Down:
        name = "down"
        context_chars = 10_000

        async def chat(self, messages, tools):
            raise LLMError("Failed to connect to Ollama")

    incident = Incident(id="t", mode="team", model="down", created_at="2026-12-25T00:00:00Z")
    with pytest.raises(LLMError):
        asyncio.run(diagnose(incident, Down(), Tracer()))
    assert incident.diagnosis is None
