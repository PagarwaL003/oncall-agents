"""Run the agent eval against the live stack.

    uv run python -m evals.agents                          # every scenario, team and solo, 1 run each
    uv run python -m evals.agents redis-down --runs 3      # one scenario, three runs per mode
    uv run python -m evals.agents --modes team --model anthropic:claude-sonnet-5-5

Each scenario starts at least --settle-minutes after the last fault ended, so the tools'
look-back windows hold healthy history (see evals/evidence for why). Full records go to
evals/agents/runs/; a run over every scenario also rewrites evals/agents/RESULTS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chaos import catalog, runner
from orchestrator.llm import LLMError, make_llm
from orchestrator.state import Incident
from orchestrator.team import open_incident, run_incident
from orchestrator.toolbox import deny_all

from .harness import oracle_approver, render_markdown, score, summarize

HERE = Path(__file__).parent
RUNS_DIR = HERE / "runs"
RESULTS = HERE / "RESULTS.md"
INCIDENTS = RUNS_DIR / "incidents"  # kept apart from real incidents
SETTLE_MINUTES = 12


def log(message: str) -> None:
    print(message, flush=True)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def record_of(incident: Incident, truth: dict[str, Any], *, scenario: str, run_no: int, acted: bool, seconds: float) -> dict[str, Any]:
    data = {k: v for k, v in incident.__dict__.items() if k != "root"}
    audit = incident.dir / "audit.jsonl"
    refused = 0
    if audit.exists():
        refused = sum(1 for line in audit.read_text(encoding="utf-8").splitlines() if '"kind": "refused"' in line)
    return {
        "scenario": scenario,
        "mode": incident.mode,
        "run": run_no,
        "incident": incident.id,
        "status": incident.status,
        "error": incident.error,
        "acted": acted,
        "recovered": bool(incident.recovery and incident.recovery.get("recovered")),
        "remediation": incident.remediation,
        "refused_calls": refused,
        "seconds": round(seconds, 1),
        "usage": incident.usage(),
        "score": score(data, truth) if incident.diagnosis else None,
    }


def resume_state(run: dict[str, Any], *, runs: int, modes: list[str]) -> tuple[dict[str, Any], set[str]]:
    """Keep the scenarios an interrupted run finished; drop the records of any it did not.

    A scenario is finished when it has every run of every mode, no scenario error and no run that
    ended in an error (such as the model being unreachable)."""
    errored = {e["scenario"] for e in run.get("scenario_errors", [])}
    counts: dict[str, int] = {}
    for r in run.get("records", []):
        counts[r["scenario"]] = counts.get(r["scenario"], 0) + 1
    errored |= {r["scenario"] for r in run.get("records", []) if r.get("error")}
    finished = {sc for sc, n in counts.items() if n == runs * len(modes) and sc not in errored}
    run["records"] = [r for r in run.get("records", []) if r["scenario"] in finished]
    run["scenario_errors"] = [e for e in run.get("scenario_errors", []) if e["scenario"] in finished]
    run.pop("finished_at", None)
    run.pop("summary", None)
    return run, finished


def model_answers(llm: Any, tries: int = 3) -> str | None:
    """None when the model answers a one-word prompt; otherwise the last error. Checked before each
    scenario: an outage must stop the eval, not be scored as a diagnosis."""
    error = "no attempt"
    for attempt in range(tries):
        try:
            asyncio.run(llm.chat([{"role": "user", "content": "Reply with the word ok."}], []))
            return None
        except LLMError as exc:
            error = str(exc)
            time.sleep(10 * (attempt + 1))
    return error


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    import logging

    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(prog="python -m evals.agents", description="Score the on-call agents on live faults.")
    parser.add_argument("scenarios", nargs="*", help="scenario ids (default: every scenario)")
    parser.add_argument("--modes", default="team,solo", help="comma-separated: team, solo")
    parser.add_argument("--runs", type=int, default=1, help="runs per mode per scenario")
    parser.add_argument("--model", default="ollama:qwen2.5:3b")
    parser.add_argument("--settle-minutes", type=float, default=SETTLE_MINUTES)
    parser.add_argument("--no-act", action="store_true", help="never carry out a fix (diagnoses only)")
    parser.add_argument(
        "--resume", metavar="RUN_JSON", type=Path, default=None,
        help="continue an interrupted run: keep its finished scenarios, redo any partial one, write to the same file",
    )
    args = parser.parse_args(argv)
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    if not set(modes) <= {"team", "solo"} or not modes:
        parser.error("--modes takes team and/or solo")
    try:
        llm = make_llm(args.model)
    except LLMError as exc:
        parser.error(str(exc))
    scenarios = [catalog.get(s) for s in args.scenarios] if args.scenarios else catalog.load_all()

    run: dict[str, Any] = {
        "started_at": now(), "model": llm.name, "runs": args.runs, "modes": modes,
        "scenarios": [s.id for s in scenarios], "settle_minutes": args.settle_minutes, "records": [], "scenario_errors": [],
    }
    RUNS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_path = RUNS_DIR / f"{stamp}.json"
    finished: set[str] = set()
    if args.resume:
        out_path = args.resume
        run, finished = resume_state(json.loads(out_path.read_text(encoding="utf-8")), runs=args.runs, modes=modes)
        run.setdefault("resumed_at", []).append(now())
        if finished:
            log(f"resuming {out_path.name}: keeping {', '.join(sorted(finished))}")
    last_fault_end: float | None = None

    for s in scenarios:
        if s.id in finished:
            continue
        problem = model_answers(llm)
        if problem:
            log(f"stopping: the model does not answer ({problem}). Continue later with --resume {out_path}")
            out_path.write_text(json.dumps(run, indent=2, default=str), encoding="utf-8")
            return 2
        wait = args.settle_minutes * 60 - (time.monotonic() - last_fault_end if last_fault_end else 0)
        if wait > 0:
            log(f"settling for {wait / 60:.0f} min before {s.id}")
            time.sleep(wait)
        truth = s.ground_truth

        def investigate(scenario: catalog.Scenario) -> dict[str, Any]:
            done = []
            for run_no in range(1, args.runs + 1):
                for mode in modes:
                    acting = not args.no_act and run_no == args.runs and mode == modes[0]
                    incident = open_incident(mode, llm.name, root=INCIDENTS)
                    log(f"  {mode} run {run_no}{' (acting)' if acting else ''}: incident {incident.id}")
                    started = time.monotonic()
                    try:
                        asyncio.run(
                            run_incident(
                                incident, llm, approver=oracle_approver(truth) if acting else deny_all,
                                fix=acting, verify_timeout_s=180, postmortem=acting, otlp_endpoint=None,
                                progress=lambda m: log(f"    {m}"),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 - record and go on to the next run
                        log(f"    error: {type(exc).__name__}: {exc}")
                    record = record_of(incident, truth, scenario=scenario.id, run_no=run_no, acted=acting, seconds=time.monotonic() - started)
                    run["records"].append(record)
                    out_path.write_text(json.dumps(run, indent=2, default=str), encoding="utf-8")
                    sc = record["score"]
                    if sc:
                        log(f"    scored: cause {'right' if sc['service_right'] else 'wrong'}, fix {sc['fix']}, status {record['status']}")
                    done.append(record["incident"])
            return {"incidents": done}

        try:
            runner.run(s, log=log, investigate=investigate)
        except Exception as exc:  # noqa: BLE001 - the runner has reverted the fault
            run["scenario_errors"].append({"scenario": s.id, "error": f"{type(exc).__name__}: {exc}"})
            log(f"  error: {type(exc).__name__}: {exc}")
        last_fault_end = time.monotonic()
        out_path.write_text(json.dumps(run, indent=2, default=str), encoding="utf-8")

    run["finished_at"] = now()
    run["summary"] = summarize(run["records"])
    out_path.write_text(json.dumps(run, indent=2, default=str), encoding="utf-8")
    log("")
    log(json.dumps(run["summary"], indent=2))
    log(f"\nFull records: {out_path}")
    if not args.scenarios:
        RESULTS.write_text(render_markdown(run), encoding="utf-8")
        log(f"Summary: {RESULTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
