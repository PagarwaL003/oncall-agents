"""Run the evidence eval against the live stack.

    uv run python -m evals.evidence                   # control pass, then every scenario (~3.5 h)
    uv run python -m evals.evidence --settle-minutes 0   # the same in ~25 min, scenarios see each other
    uv run python -m evals.evidence redis-down        # one scenario, with its control pass
    uv run python -m evals.evidence --control-only    # only the calls on the healthy stack

Each scenario's fault is injected, the probes run once its alerts fire, and the fault is reverted
(also when something fails). Full answers go to evals/evidence/runs/; a complete run also rewrites
evals/evidence/RESULTS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from chaos import catalog, runner

from .harness import PROBED_SCENARIOS, load_probes, render_markdown, render_text, run_probes, summarize

HERE = Path(__file__).parent
RUNS_DIR = HERE / "runs"
RESULTS = HERE / "RESULTS.md"

# The tools look back in time: service_health compares the last 5 minutes with the 30 before, and
# the log and change probes read up to 15 minutes. "No alert firing" is not enough between
# scenarios: the previous fault would still be in those windows (a reverted config change showed
# up as a recent change in the next scenario, a leak's full pool became the next one's baseline).
# So every scenario, and the control pass, starts at least this long after the last fault ended.
SETTLE_MINUTES = 35


def log(message: str) -> None:
    print(message, flush=True)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def settle(minutes: float, since: float | None, why: str) -> None:
    """Sleep until `minutes` have passed since the monotonic time `since` (now, if None)."""
    left = minutes * 60 - (time.monotonic() - since if since is not None else 0)
    if left > 0:
        log(f"settling for {left / 60:.0f} min {why}")
        time.sleep(left)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m evals.evidence", description="Check that the MCP tools surface each fault's key evidence."
    )
    parser.add_argument("scenarios", nargs="*", help="scenario ids (default: every scenario)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--control-only", action="store_true", help="only make the calls on the healthy stack")
    mode.add_argument("--no-control", action="store_true", help="skip the calls on the healthy stack")
    parser.add_argument(
        "--settle-minutes",
        type=float,
        default=SETTLE_MINUTES,
        help=f"wait this long after the last fault before each pass, so the tools' look-back windows "
        f"hold only healthy history (default {SETTLE_MINUTES}; 0 for a quick, contaminated run)",
    )
    args = parser.parse_args(argv)
    if args.settle_minutes < 0:
        parser.error("--settle-minutes must not be negative")

    probes = load_probes()
    scenarios = [catalog.get(s) for s in args.scenarios] if args.scenarios else [catalog.get(s) for s in PROBED_SCENARIOS]
    unprobed = [s.id for s in scenarios if s.id not in probes]
    if unprobed:
        parser.error(f"probes.yaml has no probes for {', '.join(unprobed)}")

    run: dict[str, Any] = {"started_at": now(), "settle_minutes": args.settle_minutes, "control": {}, "scenarios": {}}
    # When the last fault ended is unknown at the start, so the first pass settles in full.
    last_fault_end: float | None = None
    if not args.no_control:
        with httpx.Client(timeout=10) as client:
            log("control pass: waiting until no alert is firing")
            if runner.wait_until_quiet(client, runner.QUIET_TIMEOUT_S) is None:
                log(f"error: alerts are still firing: {runner.firing(client)}")
                return 1
        settle(args.settle_minutes, last_fault_end, "before the control pass")
        last_fault_end = time.monotonic() - args.settle_minutes * 60
        for s in scenarios:
            results = asyncio.run(run_probes(probes[s.id]))
            run["control"][s.id] = results
            matched = [r["call"] for r in results if r["found"] and not r["also_when_healthy"]]
            log(f"  {s.id}: {len(matched)} presence probes matched on the healthy stack" + (f": {matched}" if matched else ""))

    if not args.control_only:
        for s in scenarios:
            captured: dict[str, Any] = {}

            def investigate(scenario: catalog.Scenario, captured: dict[str, Any] = captured) -> dict[str, Any]:
                captured["probes"] = asyncio.run(run_probes(probes[scenario.id]))
                return summarize(captured["probes"])

            settle(args.settle_minutes, last_fault_end, f"before {s.id}")
            error = None
            try:
                outcome = runner.run(s, log=log, investigate=investigate)
            except Exception as exc:  # noqa: BLE001 - the runner has reverted the fault; record it and go on
                outcome, error = {}, f"{type(exc).__name__}: {exc}"
                log(f"  error: {error}")
            last_fault_end = time.monotonic()
            run["scenarios"][s.id] = {
                "alerts_fired": outcome.get("expected_alerts_fired"),
                "time_to_alerts_s": outcome.get("time_to_expected_alerts_s"),
                "time_to_recover_s": outcome.get("time_to_recover_s"),
                "error": error,
                "probes": captured.get("probes", []),
            }

    run["finished_at"] = now()
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(run, indent=2), encoding="utf-8")
    print()
    print(render_text(run))
    print(f"\nFull answers: {path}")
    if not args.scenarios and not args.no_control and not args.control_only:
        RESULTS.write_text(render_markdown(run), encoding="utf-8")
        print(f"Summary: {RESULTS}")
    records = run["scenarios"].values()
    ok = all(not r["error"] and r["probes"] and all(p["found"] for p in r["probes"]) for r in records)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
