"""Tool-selection eval: given an on-call request, does a model pick the right MCP tool?

All 22 tools of the three servers are offered to a local model through Ollama, with a short system
prompt and the request as the only message. The model's first tool call is graded against the
case's acceptable tools and, where the case pins them, key arguments such as the service. No tool
is ever executed.

What this eval tunes is the tool descriptions. The cases are split: dev cases may guide changes to
the descriptions; test cases are held out, to show whether a change generalizes.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from mcp import Client

CASES_FILE = Path(__file__).with_name("cases.yaml")
SPLITS = ("dev", "test")
CONTEXT_TOKENS = 8192  # the 22 tool definitions alone take about 4k tokens
SYSTEM_PROMPT = (
    "You help an on-call engineer investigate and fix incidents in an online shop. Its services are "
    "gateway, orders, payments and inventory; its data stores are postgres and redis; payments calls an "
    "external payment provider. Answer the request by calling exactly one tool: the one that answers it "
    "most directly."
)

# A chat function takes the messages and the tool definitions and returns the model's answer:
# {"tool": name or None, "args": {...}, "content": text, "prompt_tokens": int or None}.
Chat = Callable[[list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]]


@dataclass(frozen=True)
class Case:
    id: str
    split: str
    request: str
    tools: tuple[str, ...]  # acceptable tools, the best first
    args: dict[str, tuple[str, ...]]  # argument -> acceptable values, compared case-insensitively


def load_cases(path: Path = CASES_FILE) -> list[Case]:
    """The cases in the file. Raises ValueError naming every problem."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    if not isinstance(data, list):
        raise ValueError(f"{path.name} must hold a list of cases")
    problems: list[str] = []
    cases: list[Case] = []
    seen: set[str] = set()
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            problems.append(f"case {i}: must be a mapping")
            continue
        case_id = str(item.get("id") or "")
        where = f"case {case_id or i}"
        if not case_id:
            problems.append(f"{where}: needs an id")
        elif case_id in seen:
            problems.append(f"{where}: duplicate id")
        seen.add(case_id)
        if item.get("split") not in SPLITS:
            problems.append(f"{where}: split must be one of {', '.join(SPLITS)}")
        request = str(item.get("request") or "").strip()
        if not request:
            problems.append(f"{where}: needs a request")
        tools = [item["tools"]] if isinstance(item.get("tools"), str) else item.get("tools")
        if not isinstance(tools, list) or not tools or not all(isinstance(t, str) and t for t in tools):
            problems.append(f"{where}: tools must list one or more tool names, the best first")
            continue
        args = item.get("args") or {}
        if not isinstance(args, dict):
            problems.append(f"{where}: args must map argument names to acceptable values")
            continue
        cases.append(
            Case(
                id=case_id,
                split=str(item.get("split")),
                request=request,
                tools=tuple(tools),
                args={str(k): tuple(str(v) for v in (vs if isinstance(vs, list) else [vs])) for k, vs in args.items()},
            )
        )
    if problems:
        raise ValueError(f"{path.name}: " + "; ".join(problems))
    return cases


async def mcp_tools(instances: dict[str, Any] | None = None) -> list[Any]:
    """Every tool of the three servers, as the servers describe them to any client."""
    from evals.evidence.harness import servers

    instances = instances if instances is not None else servers()
    tools: list[Any] = []
    async with AsyncExitStack() as stack:
        for server in instances.values():
            client = await stack.enter_async_context(Client(server))
            tools += (await client.list_tools()).tools
    return tools


_KEPT = ("type", "description", "enum", "items")


def to_ollama(tool: Any) -> dict[str, Any]:
    """An MCP tool as an Ollama function definition. Ollama's client keeps only the type,
    description, enum and items of each parameter, so ranges and defaults must be stated in
    the descriptions (they are)."""
    schema = tool.input_schema or {}
    properties: dict[str, Any] = {}
    for name, spec in (schema.get("properties") or {}).items():
        kept = {key: spec[key] for key in _KEPT if key in spec}
        kept.setdefault("type", "string")
        if isinstance(kept.get("items"), dict):
            kept["items"] = {key: value for key, value in kept["items"].items() if key in ("type", "enum")}
        properties[name] = kept
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": {"type": "object", "properties": properties, "required": list(schema.get("required", []))},
        },
    }


def fingerprint(specs: list[dict[str, Any]]) -> str:
    """A short hash of the tool definitions the model saw, tying results to one version of them."""
    return hashlib.sha256(json.dumps(specs, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def ollama_chat(model: str, host: str | None = None, seed: int = 7) -> Chat:
    """A chat function backed by a local Ollama model, deterministic (temperature 0, fixed seed)."""
    import ollama

    client = ollama.Client(host=host) if host else ollama.Client()
    options = {"temperature": 0, "seed": seed, "num_ctx": CONTEXT_TOKENS}

    def chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        response = client.chat(model=model, messages=messages, tools=tools, options=options)
        message = response.message
        calls = message.tool_calls or []
        answer: dict[str, Any] = {
            "tool": None,
            "args": {},
            "content": message.content or "",
            "prompt_tokens": getattr(response, "prompt_eval_count", None),
        }
        if calls:
            answer.update(tool=calls[0].function.name, args=dict(calls[0].function.arguments or {}))
        return answer

    return chat


def _norm(value: Any) -> str:
    return str(value).strip().lower()


def grade(case: Case, tool: str | None, args: dict[str, Any]) -> tuple[bool, bool | None]:
    """(right tool, right arguments). Arguments are graded only when the case pins some and the
    model chose the best tool, whose parameters the case describes; otherwise None. A pinned
    argument must be given, even when the pinned value is empty."""
    right_tool = tool in case.tools
    if not case.args or tool != case.tools[0]:
        return right_tool, None
    right_args = all(
        name in args and _norm(args[name]) in {_norm(v) for v in values} for name, values in case.args.items()
    )
    return right_tool, right_args


def run_cases(
    cases: list[Case], specs: list[dict[str, Any]], chat: Chat, log: Callable[[str], None] = print
) -> list[dict[str, Any]]:
    results = []
    for case in cases:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": case.request}]
        started = time.perf_counter()
        answer = chat(messages, specs)
        seconds = time.perf_counter() - started
        right_tool, right_args = grade(case, answer["tool"], answer["args"])
        results.append(
            {
                "id": case.id,
                "split": case.split,
                "request": case.request,
                "expected": list(case.tools),
                "expected_args": {k: list(v) for k, v in case.args.items()},
                "tool": answer["tool"],
                "args": answer["args"],
                "content": answer["content"][:500],
                "prompt_tokens": answer.get("prompt_tokens"),
                "right_tool": right_tool,
                "right_args": right_args,
                "seconds": round(seconds, 2),
            }
        )
        mark = "ok  " if right_tool else "MISS"
        log(f"  {mark} {case.split:<4} {case.id}: {answer['tool'] or '(no tool call)'}")
    return results


def summary(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for split in (*SPLITS, "all"):
        rs = [r for r in results if split == "all" or r["split"] == split]
        if not rs:
            continue
        graded = [r for r in rs if r["right_args"] is not None]
        out[split] = {
            "cases": len(rs),
            "right_tool": sum(r["right_tool"] for r in rs),
            "args_graded": len(graded),
            "right_args": sum(r["right_args"] for r in graded),
            "no_tool_call": sum(r["tool"] is None for r in rs),
            "mean_seconds": round(sum(r["seconds"] for r in rs) / len(rs), 2),
        }
    return out


def confusions(results: list[dict[str, Any]]) -> list[tuple[str, str, int]]:
    """(expected best tool, tool chosen instead, how often), most frequent first."""
    counts = Counter((r["expected"][0], r["tool"] or "(no tool call)") for r in results if not r["right_tool"])
    return [(expected, got, n) for (expected, got), n in counts.most_common()]


def _score(s: dict[str, Any] | None, key: str = "right_tool", total: str = "cases") -> str:
    if not s or not s[total]:
        return "n/a"
    return f"{s[key]}/{s[total]} ({100 * s[key] / s[total]:.0f}%)"


def render_text(run: dict[str, Any]) -> str:
    s = run["summary"]
    lines = [
        f"{run['label']}: {run['model']}, tool definitions {run['fingerprint']}",
        f"  right tool: dev {_score(s.get('dev'))}, test {_score(s.get('test'))}, all {_score(s.get('all'))}",
        f"  right arguments (when the best tool was chosen): {_score(s.get('all'), 'right_args', 'args_graded')}",
        f"  no tool call: {s['all']['no_tool_call'] if s.get('all') else 0}; mean {s['all']['mean_seconds'] if s.get('all') else 0} s per case",
    ]
    tokens = [r["prompt_tokens"] for r in run["results"] if r.get("prompt_tokens")]
    if tokens:
        lines.append(f"  prompt size: {max(tokens)} tokens at most (context {run.get('context_tokens', CONTEXT_TOKENS)})")
    wrong = confusions(run["results"])
    if wrong:
        lines.append("  confusions (expected -> chosen):")
        lines += [f"    {expected} -> {got}: {n}" for expected, got, n in wrong]
    return "\n".join(lines)


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(runs: list[dict[str, Any]]) -> str:
    lines = [
        "# Tool-selection eval results",
        "",
        "A local model is offered all 22 tools of the three MCP servers and one on-call request, and must "
        "call the tool that answers it most directly (no tool is executed). Dev cases may guide changes to "
        "the tool descriptions; test cases are held out. **Right arguments** counts the cases that pin an "
        "argument (such as the service) among those where the model chose the best tool.",
        "",
        "| Run | Model | Tool definitions | Dev: right tool | Test: right tool | Right arguments | No tool call |",
        "|---|---|---|---|---|---|---|",
    ]
    for run in runs:
        s = run["summary"]
        lines.append(
            f"| {_md(run['label'])} ({run['started_at'][:16].replace('T', ' ')}) | {run['model']} | `{run['fingerprint']}` | "
            f"{_score(s.get('dev'))} | {_score(s.get('test'))} | {_score(s.get('all'), 'right_args', 'args_graded')} | "
            f"{s['all']['no_tool_call'] if s.get('all') else 'n/a'} |"
        )
    if runs:
        latest = runs[-1]
        misses = [r for r in latest["results"] if not r["right_tool"] or r["right_args"] is False]
        lines += ["", f"## Misses in the latest run ({_md(latest['label'])})", ""]
        if misses:
            lines += ["| Case | Split | Request | Expected | Chosen |", "|---|---|---|---|---|"]
            for r in misses:
                chosen = r["tool"] or "(no tool call)"
                if r["right_tool"]:
                    chosen += f" with {json.dumps(r['args'])}"
                lines.append(
                    f"| {r['id']} | {r['split']} | {_md(r['request'])} | {', '.join(r['expected'])} | {_md(chosen)} |"
                )
        else:
            lines.append("None.")
    lines.append("")
    return "\n".join(lines)
