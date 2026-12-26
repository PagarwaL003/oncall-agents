"""The incident page: one self-contained HTML file per incident, plus an index of all of them.

Everything comes from the incident's folder (state.json, events.jsonl, audit.jsonl), so a page
can be written for any incident, finished or not, and opened without a server.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .audit import verify
from .roles import INVESTIGATORS
from .state import INCIDENTS_DIR, Incident, list_incidents

STATUS_TONE = {
    "resolved": "good", "escalated": "warn", "diagnosed": "warn", "fixing": "warn", "investigating": "warn",
    "unresolved": "bad", "refused": "warn", "failed": "bad", "no_incident": "muted",
}

CSS = """
:root { --bg:#fbfbfa; --fg:#1d1d1f; --muted:#6b6b70; --line:#e4e4e2; --card:#fff; --good:#1f7a4d; --warn:#9a6200; --bad:#b3261e; --accent:#3557c7; }
@media (prefers-color-scheme: dark) { :root { --bg:#151517; --fg:#ececee; --muted:#a0a0a8; --line:#2c2c31; --card:#1d1d21; --good:#5cc08a; --warn:#e0a640; --bad:#ef6b62; --accent:#8aa2ff; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1040px; margin: 0 auto; padding: 32px 20px 64px; }
h1 { font-size: 24px; margin: 0 0 4px; } h2 { font-size: 17px; margin: 32px 0 10px; } h3 { font-size: 15px; margin: 0 0 6px; }
.muted { color: var(--muted); } .mono, code, pre { font-family: ui-monospace, "Cascadia Code", Consolas, monospace; font-size: 13px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 16px 18px; margin: 10px 0; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.kv dt { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; } .kv dd { margin: 0 0 10px; }
.pill { display:inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid currentColor; }
.good { color: var(--good); } .warn { color: var(--warn); } .bad { color: var(--bad); } .muted-tone { color: var(--muted); }
table { width: 100%; border-collapse: collapse; } th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { font-size: 12px; color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: .04em; }
details summary { cursor: pointer; } pre { white-space: pre-wrap; word-break: break-word; margin: 6px 0 0; }
.wf { position: relative; height: 18px; } .wf span { position: absolute; top: 3px; height: 12px; border-radius: 3px; background: var(--accent); opacity: .75; }
.wf span.err { background: var(--bad); } .wf-row td { padding: 3px 8px; } .wf-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 260px; }
ul.timeline { list-style: none; padding: 0; margin: 0; } ul.timeline li { padding: 4px 0; border-bottom: 1px dashed var(--line); }
a { color: var(--accent); }
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def markdown(text: str) -> str:
    """Just enough Markdown for a postmortem: headings, bullets, paragraphs, bold, code."""
    out, para, items = [], [], []

    def inline(s: str) -> str:
        s = esc(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        return re.sub(r"`(.+?)`", r"<code>\1</code>", s)

    def flush() -> None:
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in items) + "</ul>")
            items.clear()

    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
        elif m := re.match(r"^(#{1,6})\s+(.*)", stripped):
            flush()
            level = min(len(m.group(1)) + 2, 6)
            out.append(f"<h{level}>{inline(m.group(2))}</h{level}>")
        elif m := re.match(r"^[-*]\s+(.*)", stripped) or re.match(r"^\d+\.\s+(.*)", stripped):
            if para:
                flush()
            items.append(m.group(1))
        else:
            if items:
                flush()
            para.append(stripped)
    flush()
    return "\n".join(out)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _waterfall(spans: list[dict[str, Any]]) -> str:
    if not spans:
        return "<p class='muted'>No trace recorded.</p>"
    start = min(s["start"] for s in spans)
    end = max(s["start"] + s["seconds"] for s in spans)
    total = max(end - start, 0.001)
    by_id = {s["span_id"]: s for s in spans}

    def depth(s: dict[str, Any]) -> int:
        d, p = 0, s.get("parent_id")
        while p in by_id and d < 10:
            d, p = d + 1, by_id[p].get("parent_id")
        return d

    rows = []
    # Windows' clock ticks every ~15 ms, so a child can share its parent's start time: break ties by depth.
    ordered = sorted(spans, key=lambda s: (round(s["start"], 2), depth(s)))
    shown = [s for s in ordered if s["name"] != "llm" or s["seconds"] > 0.5][:400]
    for s in shown:
        left = (s["start"] - start) / total * 100
        width = max(s["seconds"] / total * 100, 0.3)
        agent = s.get("attributes", {}).get("agent", "")
        label = f"{'&nbsp;' * 3 * depth(s)}{esc(s['name'])}"
        cls = "err" if s.get("error") else ""
        rows.append(
            f"<tr class='wf-row'><td class='wf-name mono' title='{esc(s['name'])}'>{label}</td><td class='muted mono'>{esc(agent)}</td>"
            f"<td class='mono'>{s['seconds']:.2f}s</td><td style='width:55%'><div class='wf'><span class='{cls}' "
            f"style='left:{left:.2f}%;width:{width:.2f}%'></span></div></td></tr>"
        )
    note = "" if len(shown) == len(spans) else f"<p class='muted'>Showing {len(shown)} of {len(spans)} spans (short model calls hidden).</p>"
    return f"{note}<table><tr><th>Span</th><th>Agent</th><th>Time</th><th>When</th></tr>{''.join(rows)}</table>"


def _agent_card(title: str, run: dict[str, Any]) -> str:
    data = run.get("data") or {}
    summary = data.get("summary") or run.get("error") or run.get("answer", "")[:400] or "no answer"
    evidence = data.get("evidence") or []
    calls = run.get("tool_calls") or []
    call_rows = "".join(
        f"<li class='mono'>{esc(c['tool'])}({esc(json.dumps(c.get('args', {})))})"
        + (" <span class='bad'>refused</span>" if c.get("refused") else "")
        + (" <span class='muted'>repeat</span>" if c.get("repeat") else "")
        + (" <span class='warn'>error</span>" if c.get("is_error") else "")
        + "</li>"
        for c in calls
    )
    ev = "".join(f"<li>{esc(e)}</li>" for e in evidence)
    return (
        f"<div class='card'><h3>{esc(title)}</h3><p>{esc(summary)}</p>"
        + (f"<ul>{ev}</ul>" if ev else "")
        + f"<details><summary class='muted'>{len(calls)} tool calls, {run.get('steps', 0)} steps, "
        f"{run.get('input_tokens', 0) + run.get('output_tokens', 0)} tokens, stopped: {esc(run.get('stopped'))}</summary>"
        f"<ul>{call_rows}</ul><pre>{esc(run.get('answer', ''))}</pre></details></div>"
    )


def render(incident: Incident) -> str:
    events = _read_jsonl(incident.dir / "events.jsonl")
    audit = _read_jsonl(incident.dir / "audit.jsonl")
    spans = [e for e in events if e.get("type") == "span"]
    d = incident.diagnosis or {}
    rc, fix = d.get("root_cause", {}), d.get("remediation", {})
    tone = STATUS_TONE.get(incident.status, "muted")
    usage = incident.usage()
    audit_problems = verify(incident.dir / "audit.jsonl") if audit else []

    parts = [
        f"<h1>Incident {esc(incident.id)}</h1>",
        f"<p class='muted'>{esc(incident.mode)} &middot; {esc(incident.model)} &middot; opened {esc(incident.created_at)}"
        + (f" &middot; closed {esc(incident.finished_at)}" if incident.finished_at else "")
        + f" &nbsp; <span class='pill {tone}'>{esc(incident.status)}</span></p>",
    ]
    if incident.note:
        parts.append(f"<div class='card'><strong>Reported:</strong> {esc(incident.note)}</div>")
    if incident.error:
        parts.append(f"<div class='card bad'><strong>Error:</strong> {esc(incident.error)}</div>")

    alerts = "".join(f"<li>{esc(a.get('name'))} on <strong>{esc(a.get('service'))}</strong> ({esc(a.get('state'))})</li>" for a in incident.alerts)
    parts.append(
        "<div class='grid'>"
        f"<div class='card kv'><dl><dt>Root cause</dt><dd><strong>{esc(rc.get('service', '?'))}</strong> &middot; {esc(rc.get('category', '?'))}</dd>"
        f"<dt>Confidence</dt><dd>{esc(d.get('confidence', '?'))}</dd></dl></div>"
        f"<div class='card kv'><dl><dt>Fix</dt><dd><strong>{esc(fix.get('action', '?'))}</strong> {esc(fix.get('service', ''))} {esc(fix.get('key') or '')}</dd>"
        f"<dt>Recovery</dt><dd>{esc(json.dumps(incident.recovery) if incident.recovery else 'not checked')}</dd></dl></div>"
        f"<div class='card kv'><dl><dt>Effort</dt><dd>{usage['agents']} agent runs, {usage['tool_calls']} tool calls</dd>"
        f"<dt>Model</dt><dd>{usage['input_tokens'] + usage['output_tokens']} tokens, {usage['model_seconds']} s</dd></dl></div>"
        "</div>"
    )
    if rc.get("summary"):
        evidence = "".join(f"<li>{esc(e)}</li>" for e in d.get("evidence", []))
        parts.append(f"<div class='card'><h3>Diagnosis</h3><p>{esc(rc['summary'])}</p>"
                     + (f"<ul>{evidence}</ul>" if evidence else "") + "</div>")
    if alerts:
        parts.append(f"<h2>Alerts at triage</h2><div class='card'><ul>{alerts}</ul></div>")
    if incident.remediation:
        r = incident.remediation
        call = r.get("call")
        parts.append(
            "<h2>The fix</h2><div class='card'>"
            + (f"<p class='mono'>{esc(call['tool'])}({esc(json.dumps(call['args']))})</p>" if call else "<p>No tool call.</p>")
            + f"<p>Approved: <strong>{esc(r.get('approved'))}</strong> &middot; applied: <strong>{esc(r.get('applied'))}</strong></p>"
            + (f"<p class='warn'>{esc(r['error'])}</p>" if r.get("error") else "")
            + (f"<pre>{esc(r.get('result', ''))}</pre>" if r.get("result") else "")
            + "</div>"
        )
    parts.append("<h2>Timeline</h2><div class='card'><ul class='timeline'>"
                 + "".join(f"<li class='mono'>{esc(p)}</li>" for p in incident.progress) + "</ul></div>")

    if incident.findings or incident.diagnosis_run:
        parts.append("<h2>Agents</h2>")
        if incident.plan:
            plan = {k: v for k, v in incident.plan.items() if not k.startswith("_")}
            parts.append(f"<div class='card'><h3>Commander's plan</h3><pre>{esc(json.dumps(plan, indent=1))}</pre></div>")
        for role in INVESTIGATORS:
            if role.name in incident.findings:
                parts.append(_agent_card(role.title, incident.findings[role.name]))
        if incident.diagnosis_run:
            parts.append(_agent_card("commander's diagnosis" if incident.mode == "team" else "solo agent", incident.diagnosis_run))

    if incident.postmortem:
        parts.append(f"<h2>Postmortem</h2><div class='card'>{markdown(incident.postmortem)}</div>")

    parts.append(f"<h2>Trace</h2><div class='card'><p class='muted'>Trace id <span class='mono'>{esc(incident.trace_id)}</span> "
                 "(also in Jaeger, service oncall-agents).</p>" + _waterfall(spans) + "</div>")

    rows = "".join(
        f"<tr><td class='mono'>{r.get('seq')}</td><td>{esc(r.get('kind'))}</td><td>{esc(r.get('agent'))}</td>"
        f"<td class='mono'>{esc(r.get('tool'))}({esc(json.dumps(r.get('args')) if r.get('args') is not None else '')})</td>"
        f"<td>{esc(r.get('approved', '')) if r.get('kind') == 'approval' else ('error' if r.get('is_error') else ('' if r.get('kind') != 'refused' else 'refused'))}</td></tr>"
        for r in audit
    )
    integrity = "<span class='good'>hash chain intact</span>" if not audit_problems else f"<span class='bad'>{esc('; '.join(audit_problems))}</span>"
    parts.append(f"<h2>Audit log</h2><div class='card'><p>{len(audit)} records &middot; {integrity}</p>"
                 f"<details><summary class='muted'>Show records</summary><table><tr><th>#</th><th>Kind</th><th>Agent</th><th>Call</th><th>Outcome</th></tr>{rows}</table></details></div>")

    body = "\n".join(parts)
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>Incident {esc(incident.id)}</title><style>{CSS}</style></head><body><main>"
            f"<p><a href='../index.html'>&larr; All incidents</a></p>{body}"
            f"<p class='muted' style='margin-top:40px'>Written {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%SZ')} by orchestrator.report.</p>"
            "</main></body></html>")


def write_report(incident: Incident) -> Path:
    path = incident.dir / "report.html"
    path.write_text(render(incident), encoding="utf-8")
    write_index(incident.root)
    return path


def write_index(root: Path = INCIDENTS_DIR) -> Path:
    rows = []
    for inc in list_incidents(root):
        rc = (inc.diagnosis or {}).get("root_cause", {})
        tone = STATUS_TONE.get(inc.status, "muted")
        link = f"{esc(inc.id)}/report.html"
        rows.append(
            f"<tr><td class='mono'><a href='{link}'>{esc(inc.id)}</a></td><td>{esc(inc.mode)}</td>"
            f"<td><span class='pill {tone}'>{esc(inc.status)}</span></td><td>{esc(rc.get('service', '-'))}</td>"
            f"<td>{esc(rc.get('category', '-'))}</td><td class='muted'>{esc(inc.model)}</td></tr>"
        )
    page = (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'>"
            f"<title>Incidents</title><style>{CSS}</style></head><body><main><h1>Incidents</h1>"
            "<p class='muted'>Handled by the AI on-call team. Write a page with <span class='mono'>oncall report &lt;id&gt;</span>.</p>"
            "<div class='card'><table><tr><th>Incident</th><th>Mode</th><th>Status</th><th>Root cause</th><th>Category</th><th>Model</th></tr>"
            + "".join(rows) + "</table></div></main></body></html>")
    root.mkdir(parents=True, exist_ok=True)
    path = root / "index.html"
    path.write_text(page, encoding="utf-8")
    return path
