"""The evidence eval's probes and harness, checked without the live stack.

A typo in probes.yaml would otherwise surface only 25 minutes into a live run.
"""

from pathlib import Path

import pytest
import yaml
from mcp import Client

from chaos import catalog
from evals.evidence import harness


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_every_scenario_has_probes_that_can_tell_a_fault_from_no_fault():
    # The evidence eval (phase 2) covers the first five scenarios; the agent eval covers all.
    probes = harness.load_probes()
    assert set(probes) == set(harness.PROBED_SCENARIOS)
    assert set(probes) <= {s.id for s in catalog.load_all()}
    for scenario, items in probes.items():
        assert len(items) >= 4, scenario
        assert sum(not p.also_when_healthy for p in items) >= 3, scenario


@pytest.mark.anyio
async def test_every_probe_calls_an_existing_read_only_tool_with_valid_arguments():
    probes = [p for items in harness.load_probes().values() for p in items]
    for name, server in harness.servers().items():
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        for p in (p for p in probes if p.server == name):
            assert p.tool in tools, p.call
            assert tools[p.tool].annotations.read_only_hint, p.call
            schema = tools[p.tool].input_schema
            assert set(p.args) <= set(schema.get("properties", {})), p.call
            assert set(schema.get("required", [])) <= set(p.args), p.call


def _write(tmp_path: Path, probe: dict) -> Path:
    path = tmp_path / "probes.yaml"
    path.write_text(yaml.safe_dump({"some-scenario": [probe]}), encoding="utf-8")
    return path


GOOD = {"evidence": "e", "server": "infra", "tool": "list_containers", "expect": ["x"]}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"server": "nope"}, "server must be one of"),
        ({"expect": ["("]}, "bad regular expression"),
        ({"expect": []}, "expect must be one or more"),
        ({"expect": [""]}, "expect must be one or more"),
        ({"args": [1]}, "args must be a mapping"),
        ({"typo": 1}, "unknown fields typo"),
    ],
)
def test_bad_probes_are_refused_with_the_reason(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        harness.load_probes(_write(tmp_path, {**GOOD, **change}))


def test_a_probe_without_expectations_is_refused(tmp_path):
    probe = {k: v for k, v in GOOD.items() if k != "expect"}
    with pytest.raises(ValueError, match="missing expect"):
        harness.load_probes(_write(tmp_path, probe))


def test_a_single_pattern_may_be_a_string(tmp_path):
    (probe,) = harness.load_probes(_write(tmp_path, {**GOOD, "expect": "x+"}))["some-scenario"]
    assert probe.expect == ("x+",)
    assert probe.call == "infra.list_containers()"


def test_check_needs_every_pattern_and_fails_on_tool_errors():
    probe = harness.Probe("e", "infra", "t", {}, ("^a line$", r"b \d"))
    assert harness.check(probe, "x\na line\nb 7", is_error=False) == []
    assert harness.check(probe, "a line", is_error=False) == [r"b \d"]
    assert harness.check(probe, "a line\nb 7", is_error=True) == list(probe.expect)


@pytest.mark.anyio
async def test_probes_of_tools_that_change_the_stack_are_refused_before_any_call(monkeypatch):
    from mcp_servers.infra import server as infra

    def boom(*args, **kwargs):
        raise AssertionError("the stack must not be touched")

    monkeypatch.setattr(infra.core, "restart", boom)
    monkeypatch.setattr(infra.stack, "find", boom)
    probe = harness.Probe("e", "infra", "restart_service", {"service": "orders", "reason": "x"}, ("x",))
    with pytest.raises(ValueError, match="refused: infra.restart_service"):
        await harness.run_probes([probe], instances={"infra": infra.mcp})


def _result(call: str, found: bool, also: bool = False, chars: int = 100) -> dict:
    return {
        "call": call,
        "evidence": f"evidence for {call}",
        "also_when_healthy": also,
        "found": found,
        "is_error": False,
        "missing": [] if found else ["pattern"],
        "chars": chars,
        "seconds": 0.5,
        "answer": "line one\nline two",
    }


def _run() -> dict:
    return {
        "started_at": "2026-12-12T10:00:00+00:00",
        "finished_at": "2026-12-12T10:05:00+00:00",
        "control": {"s1": [_result("a", False), _result("b", True), _result("c", True, also=True)]},
        "scenarios": {
            "s1": {
                "alerts_fired": True,
                "time_to_alerts_s": 61.0,
                "time_to_recover_s": 90.0,
                "error": None,
                "probes": [_result("a", True), _result("b", True), _result("c", False, also=True, chars=400)],
            }
        },
    }


def test_rows_compare_each_probe_with_the_healthy_stack():
    rows = harness.rows(_run())
    assert [(r["call"], r["found"], r["found_when_healthy"], r["discriminating"]) for r in rows] == [
        ("a", True, False, True),  # found only under the fault
        ("b", True, True, False),  # found on the healthy stack too
        ("c", False, True, None),  # expected when healthy: never counted
    ]


def test_a_control_result_for_another_call_is_not_compared():
    run = _run()
    run["control"]["s1"][0]["call"] = "something else"
    assert harness.rows(run)[0]["discriminating"] is None


def test_the_text_report_names_misses_and_probes_that_do_not_discriminate():
    text = harness.render_text(_run())
    assert "Evidence found by 2 of 3 probes across 1 scenarios." in text
    assert "discriminate (found under the fault, not on the healthy stack): 1 of 2." in text
    assert "Missed evidence:\n  s1: c\n    evidence: evidence for c" in text
    assert "line one | line two" in text
    assert "do not discriminate):\n  s1: b" in text


def test_the_markdown_report_has_a_row_per_scenario_and_per_probe():
    md = harness.render_markdown(_run())
    assert "| s1 | 61 s | 2/3 | 1/2 | 200 | 0.5 s |" in md
    assert "| s1 | evidence for a | `a` | yes | yes | 100 |" in md
    assert "| s1 | evidence for c | `c` | **no** | n/a (expected when healthy) | 400 |" in md


def test_a_scenario_that_failed_is_reported_as_an_error():
    run = _run()
    run["scenarios"]["s1"].update(error="RuntimeError: alerts still firing", probes=[])
    assert "error: RuntimeError: alerts still firing" in harness.render_text(run)


def test_a_control_only_run_lists_presence_probes_that_matched():
    run = _run()
    run["scenarios"] = {}
    text = harness.render_text(run)
    assert "s1: 1 of 2 presence probes matched (b)" in text


def test_summarize_keeps_only_counts():
    assert harness.summarize(_run()["scenarios"]["s1"]["probes"]) == {
        "probes": 3,
        "evidence_found": 2,
        "missed": ["c"],
        "answer_chars": 600,
    }
