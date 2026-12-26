"""Run the tool-selection eval with a local Ollama model.

    uv run python -m evals.tool_selection --label baseline
    uv run python -m evals.tool_selection --label "clearer descriptions" --split dev

Each run is saved to evals/tool_selection/runs/, and RESULTS.md is rebuilt from every saved run.
Needs Ollama running with the model pulled (default llama3.2:3b).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from .harness import (
    CONTEXT_TOKENS,
    SYSTEM_PROMPT,
    fingerprint,
    load_cases,
    mcp_tools,
    ollama_chat,
    render_markdown,
    render_text,
    run_cases,
    summary,
    to_ollama,
)

HERE = Path(__file__).parent
RUNS_DIR = HERE / "runs"
RESULTS = HERE / "RESULTS.md"


def log(message: str) -> None:
    print(message, flush=True)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.tool_selection", description="Does a model pick the right tool?")
    parser.add_argument("--label", required=True, help="a name for this run, such as baseline")
    parser.add_argument("--model", default="llama3.2:3b", help="Ollama model (default llama3.2:3b)")
    parser.add_argument("--split", choices=["dev", "test", "all"], default="all")
    parser.add_argument("--host", default=None, help="Ollama URL (default: OLLAMA_HOST, or http://127.0.0.1:11434)")
    args = parser.parse_args(argv)

    cases = [c for c in load_cases() if args.split == "all" or c.split == args.split]
    specs = [to_ollama(tool) for tool in asyncio.run(mcp_tools())]
    run = {
        "label": args.label,
        "model": args.model,
        "split": args.split,
        "started_at": now(),
        "fingerprint": fingerprint(specs),
        "context_tokens": CONTEXT_TOKENS,
        "system_prompt": SYSTEM_PROMPT,
        "tools": specs,
    }
    log(f"{len(cases)} cases, {len(specs)} tools (definitions {run['fingerprint']}), model {args.model}")
    results = run_cases(cases, specs, ollama_chat(args.model, args.host), log)
    run.update(finished_at=now(), results=results, summary=summary(results))

    RUNS_DIR.mkdir(exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", args.label.lower()).strip("-") or "run"
    path = RUNS_DIR / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{slug}.json"
    path.write_text(json.dumps(run, indent=2), encoding="utf-8")
    print()
    print(render_text(run))
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(RUNS_DIR.glob("*.json"))]
    RESULTS.write_text(render_markdown(runs), encoding="utf-8")
    print(f"\nSaved {path}; summary of all runs in {RESULTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
