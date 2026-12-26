"""oncall: run the on-call team from the terminal.

    uv run oncall respond                     # the team handles what is firing now; you approve the fix
    uv run oncall respond --solo              # the single-agent baseline instead
    uv run oncall respond --no-fix            # diagnose only, change nothing
    uv run oncall respond --note "checkout is broken"
    uv run oncall resume <id>                 # continue an interrupted incident
    uv run oncall list | show <id> | audit <id> | report <id>

The model comes from --model or ONCALL_MODEL: "ollama:qwen2.5:3b" (the default) or
"anthropic:claude-sonnet-5-5". Traces go to the stack's collector (Jaeger, service
"oncall-agents") unless ONCALL_OTLP is set to an empty string.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from .audit import verify
from .llm import LLMError, make_llm
from . import state
from .state import Incident
from .team import open_incident, run_incident
from .toolbox import console_approver, deny_all

DEFAULT_MODEL = os.environ.get("ONCALL_MODEL", "ollama:qwen2.5:3b")
OTLP = os.environ.get("ONCALL_OTLP", "http://127.0.0.1:4318") or None


def _print(message: str) -> None:
    print(f"  {message}", flush=True)


def _summary(incident: Incident) -> str:
    d = incident.diagnosis or {}
    rc, fix = d.get("root_cause", {}), d.get("remediation", {})
    lines = [
        f"incident {incident.id} ({incident.mode}, {incident.model}): {incident.status}",
        f"  root cause: {rc.get('service', '?')} / {rc.get('category', '?')}: {rc.get('summary', '')}",
        f"  fix:        {fix.get('action', '?')} {fix.get('service', '')}" + (f" {fix.get('key')}" if fix.get("key") else ""),
    ]
    if incident.recovery:
        lines.append(f"  recovery:   {json.dumps(incident.recovery)}")
    usage = incident.usage()
    lines.append(
        f"  effort:     {usage['agents']} agent runs, {usage['tool_calls']} tool calls, "
        f"{usage['input_tokens'] + usage['output_tokens']} tokens, {usage['model_seconds']} s in the model"
    )
    lines.append(f"  files:      {incident.dir}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # The MCP servers run in this process; their per-call INFO lines would bury the progress.
    logging.basicConfig(level=logging.WARNING)
    for name in ("mcp", "httpx", "oncall_observability", "mcp_servers"):
        logging.getLogger(name).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="oncall", description="The AI on-call team.")
    sub = parser.add_subparsers(dest="command", required=True)

    r = sub.add_parser("respond", help="handle the incident that is firing now")
    r.add_argument("--solo", action="store_true", help="one agent alone (the baseline) instead of the team")
    r.add_argument("--model", default=DEFAULT_MODEL)
    r.add_argument("--no-fix", action="store_true", help="diagnose only; change nothing")
    r.add_argument("--note", help="what was reported, for example by a user")
    r.add_argument("--verify-timeout", type=float, default=300, help="seconds to wait for alerts to clear after a fix")

    s = sub.add_parser("resume", help="continue an interrupted incident")
    s.add_argument("id")
    s.add_argument("--model", help="defaults to the incident's own model")
    s.add_argument("--no-fix", action="store_true")

    sub.add_parser("list", help="past incidents")
    for name, text in (("show", "an incident's state"), ("audit", "check an incident's audit log"), ("report", "write the incident page")):
        p = sub.add_parser(name, help=text)
        p.add_argument("id")
    args = parser.parse_args(argv)

    if args.command == "list":
        for inc in state.list_incidents(state.INCIDENTS_DIR):
            d = (inc.diagnosis or {}).get("root_cause", {})
            print(f"{inc.id}  {inc.mode:4}  {inc.status:11}  {d.get('service', '-'):16} {d.get('category', '-')}")
        return 0
    if args.command == "show":
        print(_summary(Incident.load(args.id, state.INCIDENTS_DIR)))
        return 0
    if args.command == "audit":
        inc = Incident.load(args.id, state.INCIDENTS_DIR)
        problems = verify(inc.dir / "audit.jsonl")
        print("audit log intact" if not problems else "\n".join(problems))
        return 0 if not problems else 1
    if args.command == "report":
        from .report import write_report

        print(write_report(Incident.load(args.id, state.INCIDENTS_DIR)))
        return 0

    if args.command == "respond":
        incident = open_incident("solo" if args.solo else "team", args.model, note=args.note, root=state.INCIDENTS_DIR)
        model, fix, verify_timeout = args.model, not args.no_fix, args.verify_timeout
    else:
        incident = Incident.load(args.id, state.INCIDENTS_DIR)
        model, fix, verify_timeout = args.model or incident.model, not args.no_fix, 300
    try:
        llm = make_llm(model)
    except LLMError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"incident {incident.id}: the {incident.mode} is on it ({llm.name})")
    approver = console_approver if fix and sys.stdin.isatty() else deny_all
    try:
        asyncio.run(
            run_incident(incident, llm, approver=approver, fix=fix, verify_timeout_s=verify_timeout, otlp_endpoint=OTLP, progress=_print)
        )
    except KeyboardInterrupt:
        print(f"\nstopped; continue with: oncall resume {incident.id}")
        return 130
    except Exception as exc:  # noqa: BLE001 - the state is saved; say how to resume
        print(f"error: {type(exc).__name__}: {exc}\ncontinue with: oncall resume {incident.id}", file=sys.stderr)
        return 1
    print()
    print(_summary(incident))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
