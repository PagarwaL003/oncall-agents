"""Evidence eval: do the MCP tools surface the evidence an on-call engineer needs?

For each chaos scenario, chaos.runner injects the fault and waits for the expected alerts. Then,
while the fault is live, this harness calls a fixed list of read-only tools (probes.yaml) and
checks each answer for the scenario's key evidence with regular expressions. No model takes part:
this measures the tools, not an agent. A control pass first makes the same calls on the healthy
stack, which shows whether a probe's evidence also appears when nothing is wrong.

The harness never changes the stack: it refuses probes of tools that are not annotated read-only,
and it declines any request for approval.
"""

from __future__ import annotations

import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from mcp import Client
from mcp.types import ElicitResult

PROBES_FILE = Path(__file__).with_name("probes.yaml")
SERVERS = ("observability", "infra", "runbooks")
# The scenarios this eval covers: the five of phase 1. The agent eval (evals/agents) covers all.
PROBED_SCENARIOS = ("bad-config-payments", "bad-deploy-orders", "db-pool-leak-inventory", "redis-down", "slow-payment-provider")
_FIELDS = {"evidence", "server", "tool", "args", "expect", "also_when_healthy"}
_REQUIRED = {"evidence", "server", "tool", "expect"}


@dataclass(frozen=True)
class Probe:
    evidence: str  # the key evidence this call should surface
    server: str
    tool: str
    args: dict[str, Any]
    expect: tuple[str, ...]  # regular expressions; the answer must match every one
    # Expected on a healthy stack too (nothing changed, a dependency is fine, a runbook says so),
    # so it cannot discriminate between a fault and no fault.
    also_when_healthy: bool = False

    @property
    def call(self) -> str:
        args = ", ".join(f"{k}={v!r}" for k, v in self.args.items())
        return f"{self.server}.{self.tool}({args})"


def load_probes(path: Path = PROBES_FILE) -> dict[str, list[Probe]]:
    """The probes of each scenario. Raises ValueError naming every problem in the file."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must map scenario ids to lists of probes")
    problems: list[str] = []
    out: dict[str, list[Probe]] = {}
    for scenario, items in data.items():
        if not isinstance(items, list) or not items:
            problems.append(f"{scenario}: needs a list of probes")
            continue
        out[str(scenario)] = probes = []
        for i, item in enumerate(items):
            where = f"{scenario}[{i}]"
            if not isinstance(item, dict):
                problems.append(f"{where}: each probe is a mapping")
                continue
            if unknown := set(item) - _FIELDS:
                problems.append(f"{where}: unknown fields {', '.join(sorted(unknown))}")
            if missing := _REQUIRED - set(item):
                problems.append(f"{where}: missing {', '.join(sorted(missing))}")
                continue
            if item["server"] not in SERVERS:
                problems.append(f"{where}: server must be one of {', '.join(SERVERS)}")
            args = item.get("args") or {}
            if not isinstance(args, dict):
                problems.append(f"{where}: args must be a mapping")
                args = {}
            expect = [item["expect"]] if isinstance(item["expect"], str) else item["expect"]
            if not isinstance(expect, list) or not expect or not all(isinstance(x, str) and x for x in expect):
                problems.append(f"{where}: expect must be one or more regular expressions")
                continue
            for pattern in expect:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    problems.append(f"{where}: bad regular expression {pattern!r} ({exc})")
            probes.append(
                Probe(
                    evidence=str(item["evidence"]),
                    server=str(item["server"]),
                    tool=str(item["tool"]),
                    args=args,
                    expect=tuple(expect),
                    also_when_healthy=bool(item.get("also_when_healthy", False)),
                )
            )
    if problems:
        raise ValueError(f"{path.name}: " + "; ".join(problems))
    return out


def servers() -> dict[str, Any]:
    """The three MCP servers, in process, configured from the environment as in production."""
    from mcp_servers.infra.server import mcp as infra
    from mcp_servers.runbooks.server import mcp as runbooks
    from oncall_observability.server import create_server

    return {"observability": create_server(), "infra": infra, "runbooks": runbooks}


async def _decline(context: Any, params: Any) -> ElicitResult:
    """The evidence eval never changes the stack: every request for approval is refused."""
    return ElicitResult(action="decline")


def check(probe: Probe, text: str, is_error: bool) -> list[str]:
    """The expected patterns the answer lacks; all of them when the tool failed."""
    if is_error:
        return list(probe.expect)
    return [pattern for pattern in probe.expect if not re.search(pattern, text, flags=re.MULTILINE)]


async def run_probes(probes: list[Probe], instances: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Make every probe's call once and grade the answer. Probes of tools that are not
    read-only are refused before anything is called."""
    instances = instances if instances is not None else servers()
    results: list[dict[str, Any]] = []
    async with AsyncExitStack() as stack:
        clients = {
            name: await stack.enter_async_context(Client(server, elicitation_callback=_decline))
            for name, server in instances.items()
        }
        allowed: dict[str, set[str]] = {}
        for name, client in clients.items():
            tools = (await client.list_tools()).tools
            allowed[name] = {t.name for t in tools if t.annotations is not None and t.annotations.read_only_hint}
        # Raised after the clients have closed, so the caller sees a plain ValueError.
        refused = [p.call for p in probes if p.tool not in allowed.get(p.server, set())]
        for probe in [] if refused else probes:
            started = time.perf_counter()
            answer = await clients[probe.server].call_tool(probe.tool, probe.args)
            seconds = time.perf_counter() - started
            text = "\n".join(part.text for part in answer.content if hasattr(part, "text"))
            missing = check(probe, text, bool(answer.is_error))
            results.append(
                {
                    "call": probe.call,
                    "evidence": probe.evidence,
                    "also_when_healthy": probe.also_when_healthy,
                    "found": not missing,
                    "is_error": bool(answer.is_error),
                    "missing": missing,
                    "chars": len(text),
                    "seconds": round(seconds, 2),
                    "answer": text,
                }
            )
    if refused:
        raise ValueError(f"probes may only call read-only tools; refused: {', '.join(refused)}")
    return results


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts for one pass of probes, small enough to keep in the chaos run record."""
    return {
        "probes": len(results),
        "evidence_found": sum(r["found"] for r in results),
        "missed": [r["call"] for r in results if not r["found"]],
        "answer_chars": sum(r["chars"] for r in results),
    }


# Reports


def rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per probe made under a fault, with what the same call found on the healthy stack.
    A presence probe discriminates when it found its evidence under the fault but not without it;
    probes expected on a healthy stack too, and runs without a control pass, leave that unknown (None)."""
    out = []
    for scenario, record in run.get("scenarios", {}).items():
        control = run.get("control", {}).get(scenario) or []
        for i, r in enumerate(record.get("probes", [])):
            healthy = control[i] if i < len(control) and control[i]["call"] == r["call"] else None
            if r["also_when_healthy"] or healthy is None:
                discriminating = None
            else:
                discriminating = r["found"] and not healthy["found"]
            out.append(
                {
                    "scenario": scenario,
                    **{k: r[k] for k in ("call", "evidence", "also_when_healthy", "found", "missing", "chars", "seconds", "answer")},
                    "found_when_healthy": None if healthy is None else healthy["found"],
                    "discriminating": discriminating,
                }
            )
    return out


def _flat(text: str, limit: int = 300) -> str:
    flat = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f} s"


def _scenario_line(scenario: str, record: dict[str, Any], mine: list[dict[str, Any]]) -> dict[str, str]:
    presence = [r for r in mine if r["discriminating"] is not None]
    chars = [r["chars"] for r in mine]
    if record.get("error"):
        alerts = "error"
    elif record.get("alerts_fired"):
        alerts = _seconds(record.get("time_to_alerts_s"))
    else:
        alerts = "did not fire"
    return {
        "scenario": scenario,
        "alerts": alerts,
        "found": f"{sum(r['found'] for r in mine)}/{len(mine)}",
        "discriminating": f"{sum(r['discriminating'] for r in presence)}/{len(presence)}" if presence else "n/a",
        "chars": f"{sum(chars) / len(chars):.0f}" if chars else "n/a",
        "slowest": f"{max(r['seconds'] for r in mine):.1f} s" if mine else "n/a",
    }


def _control_only(run: dict[str, Any]) -> list[str]:
    lines = ["Control pass only (healthy stack): evidence that matched although nothing was wrong."]
    for scenario, results in run.get("control", {}).items():
        presence = [r for r in results if not r["also_when_healthy"]]
        leaks = [r["call"] for r in presence if r["found"]]
        lines.append(
            f"  {scenario}: {len(leaks)} of {len(presence)} presence probes matched"
            + (f" ({'; '.join(leaks)})" if leaks else "")
        )
    return lines


def render_text(run: dict[str, Any]) -> str:
    if not run.get("scenarios"):
        return "\n".join(_control_only(run))
    table = rows(run)
    presence = [r for r in table if r["discriminating"] is not None]
    lines = [f"Evidence found by {sum(r['found'] for r in table)} of {len(table)} probes across {len(run['scenarios'])} scenarios."]
    if presence:
        lines.append(
            f"Presence probes that discriminate (found under the fault, not on the healthy stack): "
            f"{sum(r['discriminating'] for r in presence)} of {len(presence)}."
        )
    lines.append("")
    lines.append(f"{'scenario':<26}{'alerts after':>13}{'evidence':>10}{'discriminating':>16}{'chars/answer':>14}{'slowest':>9}")
    for scenario, record in run["scenarios"].items():
        s = _scenario_line(scenario, record, [r for r in table if r["scenario"] == scenario])
        lines.append(
            f"{s['scenario']:<26}{s['alerts']:>13}{s['found']:>10}{s['discriminating']:>16}{s['chars']:>14}{s['slowest']:>9}"
        )
        if record.get("error"):
            lines.append(f"  error: {record['error']}")
    missed = [r for r in table if not r["found"]]
    if missed:
        lines += ["", "Missed evidence:"]
        for r in missed:
            lines.append(f"  {r['scenario']}: {r['call']}")
            lines.append(f"    evidence: {r['evidence']}")
            lines.append(f"    missing:  {' AND '.join(r['missing'])}")
            lines.append(f"    answer:   {_flat(r['answer'])}")
    leaky = [r for r in table if r["discriminating"] is False and r["found"]]
    if leaky:
        lines += ["", "Found on the healthy stack too (these probes do not discriminate):"]
        lines += [f"  {r['scenario']}: {r['call']} ({r['evidence']})" for r in leaky]
    return "\n".join(lines)


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(run: dict[str, Any]) -> str:
    table = rows(run)
    presence = [r for r in table if r["discriminating"] is not None]
    chars = [r["chars"] for r in table]
    lines = [
        "# Evidence eval results",
        "",
        f"Run from {run.get('started_at', '?')} to {run.get('finished_at', '?')} against the live stack. "
        "For each scenario the fault was injected and, once the expected alerts fired, each probe made one "
        "read-only tool call. **Found** means the answer contained the scenario's key evidence. "
        "**Discriminating** means the same call on the healthy stack (the control pass) did not contain it; "
        "probes whose evidence is expected on a healthy stack too (no change, a healthy dependency, a runbook) "
        "are not counted there.",
        "",
        f"- Evidence found by **{sum(r['found'] for r in table)} of {len(table)}** probes.",
    ]
    if presence:
        lines.append(f"- **{sum(r['discriminating'] for r in presence)} of {len(presence)}** presence probes discriminate.")
    if chars:
        lines.append(
            f"- Answers average **{sum(chars) / len(chars):.0f} characters** (about {sum(chars) / len(chars) / 4:.0f} tokens); "
            f"the longest is {max(chars)}."
        )
    lines += [
        "",
        "| Scenario | Alerts after | Evidence found | Discriminating | Chars per answer | Slowest call |",
        "|---|---|---|---|---|---|",
    ]
    for scenario, record in run.get("scenarios", {}).items():
        s = _scenario_line(scenario, record, [r for r in table if r["scenario"] == scenario])
        lines.append(f"| {s['scenario']} | {s['alerts']} | {s['found']} | {s['discriminating']} | {s['chars']} | {s['slowest']} |")
    lines += ["", "## Probes", "", "| Scenario | Evidence | Call | Found | Discriminating | Chars |", "|---|---|---|---|---|---|"]
    for r in table:
        disc = "n/a (expected when healthy)" if r["also_when_healthy"] else {True: "yes", False: "no", None: "n/a"}[r["discriminating"]]
        lines.append(
            f"| {r['scenario']} | {_md(r['evidence'])} | `{_md(r['call'])}` | {'yes' if r['found'] else '**no**'} | {disc} | {r['chars']} |"
        )
    missed = [r for r in table if not r["found"]]
    if missed:
        lines += ["", "## Missed evidence", ""]
        for r in missed:
            lines.append(f"- **{r['scenario']}**, `{_md(r['call'])}`: {_md(r['evidence'])}. Missing `{_md(' AND '.join(r['missing']))}`.")
    lines.append("")
    return "\n".join(lines)
