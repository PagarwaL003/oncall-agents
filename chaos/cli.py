"""Command line for fault injection. Run `uv run chaos --help`."""

from __future__ import annotations

import argparse
import json
import sys

import httpx
import yaml

from stackctl import core

from . import catalog, runner
from .actions import perform, switch_states


def cmd_list(args: argparse.Namespace) -> int:
    for s in catalog.load_all():
        print(f"{s.id:<26}{s.title}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    print(catalog.get(args.scenario).path.read_text(encoding="utf-8"))
    return 0


def cmd_inject(args: argparse.Namespace) -> int:
    for step in catalog.get(args.scenario).inject:
        print(perform(step))
    return 0


def cmd_revert(args: argparse.Namespace) -> int:
    for step in catalog.get(args.scenario).revert:
        print(perform(step))
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    """Undo every scenario, so the stack is back to its normal state."""
    for scenario in catalog.load_all():
        for step in scenario.revert:
            print(f"{scenario.id}: {perform(step)}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    versions = {service: core.current_version(service) for service in core.APP_SERVICES}
    configs = {service: core.current_config(service) for service in core.APP_SERVICES if core.current_config(service)}
    try:
        with httpx.Client(timeout=5) as client:
            alerts = runner.firing(client)
    except httpx.HTTPError as exc:
        alerts = [("prometheus unreachable", type(exc).__name__)]
    print(yaml.safe_dump({
        "versions": versions,
        "config_overrides": configs or "none",
        "chaos_switches": switch_states(),
        "alerts_firing": [f"{name}({service})" for name, service in alerts] or "none",
    }, sort_keys=False).rstrip())
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    scenarios = catalog.load_all() if args.all else [catalog.get(args.scenario)]
    results = []
    for scenario in scenarios:
        result = runner.run(scenario, hold_s=args.hold)
        results.append(result)
        verdict = "PASS" if result["passed"] else "FAIL"
        print(f"[{verdict}] {scenario.id}: expected alerts after {result['time_to_expected_alerts_s']}s, "
              f"recovered {result['time_to_recover_s']}s after revert; seen {json.dumps(result['alerts_seen'])}")
    failed = [r["scenario"] for r in results if not r["passed"]]
    print(f"\n{len(results) - len(failed)}/{len(results)} scenarios passed" + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chaos", description="Inject known faults into the demo shop.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list scenarios").set_defaults(fn=cmd_list)
    sub.add_parser("status", help="versions, config overrides, chaos switches and firing alerts").set_defaults(fn=cmd_status)
    sub.add_parser("reset", help="undo every scenario").set_defaults(fn=cmd_reset)
    for name, fn, helptext in [
        ("show", cmd_show, "print a scenario, including its correct answer"),
        ("inject", cmd_inject, "inject a scenario's fault and leave it"),
        ("revert", cmd_revert, "undo a scenario's fault"),
    ]:
        p = sub.add_parser(name, help=helptext)
        p.add_argument("scenario")
        p.set_defaults(fn=fn)
    p = sub.add_parser("run", help="inject, wait for the expected alerts, revert, wait for recovery")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("scenario", nargs="?")
    target.add_argument("--all", action="store_true", help="run every scenario, one after another")
    p.add_argument("--hold", type=float, default=0, help="keep the fault this many seconds after the alerts fire")
    p.set_defaults(fn=cmd_run)

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except (catalog.ScenarioError, core.StackError, RuntimeError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
