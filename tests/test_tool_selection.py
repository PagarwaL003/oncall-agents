"""The tool-selection eval's cases and harness, checked without a model.

The eval itself needs Ollama. These tests keep the cases valid against the tools the servers
really offer, keep the held-out cases out of the tool descriptions, and keep the grading honest.
"""

import asyncio
import json
import re
from collections import Counter
from pathlib import Path

import pytest
import yaml
from ollama._types import Tool as OllamaTool

from evals.tool_selection import __main__ as cli
from evals.tool_selection import harness as h


@pytest.fixture(scope="module")
def tools():
    return {t.name: t for t in asyncio.run(h.mcp_tools())}


@pytest.fixture(scope="module")
def cases():
    return h.load_cases()


def test_each_split_asks_for_every_tool_once_half_of_them_directly(cases, tools):
    assert len({c.id for c in cases}) == len(cases)
    for split in h.SPLITS:
        mine = [c for c in cases if c.split == split]
        assert Counter(c.tools[0] for c in mine) == Counter(set(tools)), split
        kinds = Counter(c.id.rsplit("-", 1)[1] for c in mine)
        assert set(kinds) == {"direct", "indirect"} and kinds["direct"] == kinds["indirect"], split


def test_cases_name_real_tools_and_valid_arguments_of_the_best_one(cases, tools):
    for c in cases:
        assert set(c.tools) <= set(tools), c.id
        assert len(set(c.tools)) == len(c.tools), c.id
        properties = tools[c.tools[0]].input_schema.get("properties", {})
        assert set(c.args) <= set(properties), c.id
        for name, values in c.args.items():
            spec = properties[name]
            if "enum" in spec:
                assert set(values) <= {str(v) for v in spec["enum"]}, (c.id, name)
            if spec.get("type") == "integer":
                for value in values:
                    number = int(value)
                    assert spec.get("minimum", number) <= number <= spec.get("maximum", number), (c.id, name)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_]+", text.lower())


def _phrases(text: str, n: int) -> set[tuple[str, ...]]:
    words = _words(text)
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def _described(tool) -> str:
    properties = (tool.input_schema or {}).get("properties", {})
    return " ".join([tool.description or "", *(p.get("description", "") for p in properties.values())])


def test_tool_descriptions_do_not_quote_the_requests(cases, tools):
    """Descriptions may be tuned on dev failures, but by better wording, not by copying requests.
    No request shares three words in a row with its best tool's description, and no held-out
    request shares four with any description."""
    every = set().union(*(_phrases(_described(t), 4) for t in tools.values()))
    for c in cases:
        assert not _phrases(c.request, 3) & _phrases(_described(tools[c.tools[0]]), 3), c.id
        if c.split == "test":
            assert not _phrases(c.request, 4) & every, c.id


def test_to_ollama_sends_everything_it_keeps(tools):
    """The Ollama client drops what its types do not model, so what to_ollama keeps must survive
    the client's own validation unchanged."""
    for tool in tools.values():
        spec = h.to_ollama(tool)
        assert OllamaTool.model_validate(spec).model_dump(exclude_none=True, by_alias=True) == spec, tool.name
        assert spec["function"]["name"] == tool.name
        assert spec["function"]["description"] == tool.description
        assert spec["function"]["parameters"]["required"] == list(tool.input_schema.get("required", []))
    traces = h.to_ollama(tools["find_traces"])["function"]["parameters"]["properties"]
    assert traces["minutes"] == {"type": "integer", "description": tools["find_traces"].input_schema["properties"]["minutes"]["description"]}
    severity = h.to_ollama(tools["save_postmortem"])["function"]["parameters"]["properties"]["severity"]
    assert severity["enum"] == ["minor", "major", "critical"]


def test_the_fingerprint_changes_with_any_description():
    spec = [{"type": "function", "function": {"name": "a", "description": "x"}}]
    other = [{"type": "function", "function": {"name": "a", "description": "y"}}]
    assert h.fingerprint(spec) == h.fingerprint(json.loads(json.dumps(spec)))
    assert h.fingerprint(spec) != h.fingerprint(other)
    assert len(h.fingerprint(spec)) == 12


RESTART = h.Case(
    id="restart-orders", split="dev", request="r", tools=("restart_service", "start_service"), args={"service": ("orders",)}
)


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("restart_service", {"service": "Orders"}, (True, True)),  # case-insensitive
        ("restart_service", {"service": " orders "}, (True, True)),
        ("restart_service", {"service": "payments"}, (True, False)),
        ("restart_service", {}, (True, False)),
        ("start_service", {"service": "payments"}, (True, None)),  # an accepted alternative: its arguments are not graded
        ("rollback_service", {"service": "orders"}, (False, None)),
        (None, {}, (False, None)),
    ],
)
def test_grade(tool, args, expected):
    assert h.grade(RESTART, tool, args) == expected


def test_grade_compares_numbers_as_text_and_needs_every_pinned_argument():
    timeout = h.Case(id="t", split="dev", request="r", tools=("update_config",), args={"key": ("A",), "value": ("",)})
    assert h.grade(timeout, "update_config", {"key": "a", "value": ""}) == (True, True)
    assert h.grade(timeout, "update_config", {"key": "a"}) == (True, False)  # empty, not left out
    assert h.grade(timeout, "update_config", {"key": "a", "value": "2000"}) == (True, False)
    minutes = h.Case(id="m", split="dev", request="r", tools=("top_error_patterns",), args={"minutes": ("30",)})
    assert h.grade(minutes, "top_error_patterns", {"minutes": 30}) == (True, True)
    free = h.Case(id="f", split="dev", request="r", tools=("get_alerts",), args={})
    assert h.grade(free, "get_alerts", {"anything": 1}) == (True, None)


def test_run_cases_sends_the_system_prompt_and_the_request_and_grades_the_first_call():
    seen = []

    def chat(messages, specs):
        seen.append((messages, specs))
        return {"tool": "restart_service", "args": {"service": "orders"}, "content": "x" * 600, "prompt_tokens": 4321}

    logged = []
    (result,) = h.run_cases([RESTART], [{"spec": 1}], chat, log=logged.append)
    assert seen == [([{"role": "system", "content": h.SYSTEM_PROMPT}, {"role": "user", "content": "r"}], [{"spec": 1}])]
    assert result["right_tool"] is True and result["right_args"] is True
    assert result["expected"] == ["restart_service", "start_service"] and result["expected_args"] == {"service": ["orders"]}
    assert result["prompt_tokens"] == 4321 and len(result["content"]) == 500
    assert logged == ["  ok   dev  restart-orders: restart_service"]


def _result(case_id, split, expected, tool, right_tool, right_args, request="r", seconds=1.0):
    return {
        "id": case_id,
        "split": split,
        "request": request,
        "expected": expected,
        "expected_args": {},
        "tool": tool,
        "args": {"service": "payments"} if right_args is False else {},
        "content": "",
        "prompt_tokens": 4000,
        "right_tool": right_tool,
        "right_args": right_args,
        "seconds": seconds,
    }


RESULTS = [
    _result("a", "dev", ["restart_service"], "restart_service", True, True, seconds=2.0),
    _result("b", "dev", ["start_service"], None, False, None),
    _result("c", "test", ["get_alerts"], "get_alerts", True, None),
    _result("d", "test", ["start_service"], "restart_service", False, None, request="is | it\nup?"),
    _result("e", "test", ["rollback_service"], "rollback_service", True, False),
]


def test_summary_counts_per_split_and_overall():
    s = h.summary(RESULTS)
    assert s["dev"] == {"cases": 2, "right_tool": 1, "args_graded": 1, "right_args": 1, "no_tool_call": 1, "mean_seconds": 1.5}
    assert s["test"] == {"cases": 3, "right_tool": 2, "args_graded": 1, "right_args": 0, "no_tool_call": 0, "mean_seconds": 1.0}
    assert s["all"]["cases"] == 5 and s["all"]["right_tool"] == 3 and s["all"]["args_graded"] == 2
    assert h.summary([r for r in RESULTS if r["split"] == "test"]).keys() == {"test", "all"}


def test_confusions_name_what_was_chosen_instead():
    assert h.confusions(RESULTS) == [("start_service", "(no tool call)", 1), ("start_service", "restart_service", 1)]


def _run(label="baseline", started="2026-12-12T10:00:00+00:00"):
    return {
        "label": label,
        "model": "llama3.2:3b",
        "fingerprint": "abc123def456",
        "started_at": started,
        "context_tokens": 8192,
        "results": RESULTS,
        "summary": h.summary(RESULTS),
    }


def test_render_text():
    text = h.render_text(_run())
    assert "baseline: llama3.2:3b, tool definitions abc123def456" in text
    assert "right tool: dev 1/2 (50%), test 2/3 (67%), all 3/5 (60%)" in text
    assert "right arguments (when the best tool was chosen): 1/2 (50%)" in text
    assert "no tool call: 1" in text and "prompt size: 4000 tokens at most (context 8192)" in text
    assert "start_service -> restart_service: 1" in text


def test_render_markdown_lists_every_run_and_the_latest_misses():
    md = h.render_markdown([_run(), _run("clearer | wording", "2026-12-12T11:30:00+00:00")])
    assert "| baseline (2026-12-12 10:00) | llama3.2:3b | `abc123def456` | 1/2 (50%) | 2/3 (67%) | 1/2 (50%) | 1 |" in md
    assert "## Misses in the latest run (clearer \\| wording)" in md
    assert "| d | test | is \\| it up? | start_service | restart_service |" in md
    assert "| b | dev | r | start_service | (no tool call) |" in md
    assert '| e | test | r | rollback_service | rollback_service with {"service": "payments"} |' in md
    assert "| a |" not in md and "| c |" not in md
    assert "None." in h.render_markdown([{**_run(), "results": RESULTS[:1], "summary": h.summary(RESULTS[:1])}])


def _write(tmp_path: Path, data) -> Path:
    path = tmp_path / "cases.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


GOOD = {"id": "x", "split": "dev", "request": "what is up", "tools": ["get_alerts"]}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"x": GOOD}, "must hold a list of cases"),
        ([{**GOOD, "id": ""}], "needs an id"),
        ([GOOD, GOOD], "case x: duplicate id"),
        ([{**GOOD, "split": "train"}], "split must be one of dev, test"),
        ([{**GOOD, "request": "  "}], "needs a request"),
        ([{**GOOD, "tools": []}], "tools must list one or more"),
        ([{**GOOD, "tools": [""]}], "tools must list one or more"),
        ([{**GOOD, "args": ["service"]}], "args must map argument names"),
        (["just text"], "case 0: must be a mapping"),
    ],
)
def test_bad_cases_are_refused_with_the_reason(tmp_path, data, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        h.load_cases(_write(tmp_path, data))


def test_every_problem_is_named_at_once_and_single_values_are_allowed(tmp_path):
    with pytest.raises(ValueError) as error:
        h.load_cases(_write(tmp_path, [{**GOOD, "split": "train"}, {**GOOD, "id": "y", "request": ""}]))
    assert "case x: split" in str(error.value) and "case y: needs a request" in str(error.value)
    (case,) = h.load_cases(_write(tmp_path, [{**GOOD, "tools": "get_alerts", "args": {"minutes": 30, "x": ["a", "b"]}}]))
    assert case.tools == ("get_alerts",) and case.args == {"minutes": ("30",), "x": ("a", "b")}


def test_the_cli_runs_every_case_of_a_split_and_saves_the_run(tmp_path, monkeypatch, cases, capsys):
    """The whole path but the model: real tool definitions from the three servers, a fake chat."""

    def fake_chat(model, host=None):
        assert model == "some-model"

        def chat(messages, specs):
            case = next(c for c in cases if c.request == messages[-1]["content"])
            return {"tool": case.tools[0], "args": {k: v[0] for k, v in case.args.items()}, "content": "", "prompt_tokens": 1}

        return chat

    monkeypatch.setattr(cli, "ollama_chat", fake_chat)
    monkeypatch.setattr(cli, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(cli, "RESULTS", tmp_path / "RESULTS.md")
    assert cli.main(["--label", "Smoke Test!", "--model", "some-model", "--split", "dev"]) == 0

    (saved,) = (tmp_path / "runs").glob("*_smoke-test.json")
    run = json.loads(saved.read_text(encoding="utf-8"))
    assert len(run["tools"]) == 22 and run["fingerprint"] == h.fingerprint(run["tools"])
    assert len(run["results"]) == sum(c.split == "dev" for c in cases)
    assert run["summary"]["dev"]["right_tool"] == run["summary"]["dev"]["cases"]
    assert run["summary"]["all"]["right_args"] == run["summary"]["all"]["args_graded"] > 0
    assert "| Smoke Test! (" in (tmp_path / "RESULTS.md").read_text(encoding="utf-8")
    assert "right tool: dev 22/22 (100%)" in capsys.readouterr().out
