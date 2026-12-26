"""Command line for the demo stack. Run `uv run stackctl --help`."""

from __future__ import annotations

import argparse
import sys
import time

import httpx

from . import core, health


def _wait_for_gateway(timeout_s: float = 180) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{health.GATEWAY}/products", timeout=3).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(3)
    return False


def cmd_build(args: argparse.Namespace) -> int:
    core.build()
    print(f"built {core.IMAGE} with tags {', '.join(core.RELEASES)}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    if not args.no_build:
        core.build()
    core.up()
    print("waiting for the gateway to serve the catalogue...")
    if not _wait_for_gateway():
        print("the gateway did not come up in time; see `uv run stackctl status`")
        return 1
    print("stack is up: shop http://127.0.0.1:8080  grafana http://127.0.0.1:3000  "
          "prometheus http://127.0.0.1:9090  jaeger http://127.0.0.1:16686")
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    core.down(wipe=args.wipe)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    rows = core.status()
    if not rows:
        print("nothing is running")
        return 0
    print(f"{'SERVICE':<16}{'STATE':<10}{'HEALTH':<11}IMAGE")
    for row in rows:
        print(f"{row['service']:<16}{row['state']:<10}{row['health'] or '-':<11}{row['image']}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    results = health.run_checks()
    for check in results:
        print(f"[{'OK' if check.ok else 'FAIL':>4}] {check.name}: {check.detail}")
    # A firing alert is information, not a broken stack.
    broken = [c for c in results if not c.ok and c.name != "no alerts are firing"]
    return 1 if broken else 0


def cmd_deploy(args: argparse.Namespace) -> int:
    entry = core.deploy(args.service, args.version, actor=args.actor, note=args.note)
    print(f"{args.service} is already at {args.version}" if entry is None else f"deployed {args.service} {entry['before']} -> {entry['after']}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    key, sep, value = args.setting.partition("=")
    if not sep:
        print("write the setting as KEY=VALUE, or KEY= to remove it")
        return 2
    entry = core.set_config(args.service, key, value or None, actor=args.actor, note=args.note)
    print("no change" if entry is None else f"{args.service}: {key} {entry['before']} -> {entry['after']}")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    core.restart(args.service, actor=args.actor, note=args.note)
    print(f"restarted {args.service}")
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    entries = core.read_changes(args.limit)
    if not entries:
        print("no changes recorded yet")
    for e in entries:
        what = f"{e.get('key')} {e.get('before')} -> {e.get('after')}" if e["kind"] == "config" else (
            f"{e.get('before')} -> {e.get('after')}" if e["kind"] == "deploy" else "")
        note = f"  ({e['note']})" if e.get("note") else ""
        print(f"{e['ts']}  {e['kind']:<8}{e['service']:<11}{what}  by {e['actor']}{note}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stackctl", description="Run the demo shop and its monitoring stack.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("build", help="build the shop image for every release").set_defaults(fn=cmd_build)
    p = sub.add_parser("up", help="build the image and start everything")
    p.add_argument("--no-build", action="store_true", help="start without rebuilding the image")
    p.set_defaults(fn=cmd_up)
    p = sub.add_parser("down", help="stop and remove the containers")
    p.add_argument("--wipe", action="store_true", help="also delete the database and metrics volumes")
    p.set_defaults(fn=cmd_down)
    sub.add_parser("status", help="list containers and their health").set_defaults(fn=cmd_status)
    sub.add_parser("check", help="check that the shop works and telemetry flows").set_defaults(fn=cmd_check)

    for name, fn, helptext in [
        ("deploy", cmd_deploy, "switch a service to another release"),
        ("config", cmd_config, "set or remove a config variable on a service"),
        ("restart", cmd_restart, "restart a service"),
    ]:
        p = sub.add_parser(name, help=helptext)
        p.add_argument("service", choices=core.APP_SERVICES)
        if name == "deploy":
            p.add_argument("version", choices=core.RELEASES)
        if name == "config":
            p.add_argument("setting", metavar="KEY=VALUE")
        p.add_argument("--actor", default="human", help="who is making the change (default: human)")
        p.add_argument("--note", help="why, in a few words")
        p.set_defaults(fn=fn)

    p = sub.add_parser("history", help="show recorded deploys and config changes")
    p.add_argument("-n", "--limit", type=int, default=20)
    p.set_defaults(fn=cmd_history)

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except core.StackError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
