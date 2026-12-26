"""How an incident is handled, start to finish.

    triage      code reads the alerts and the service overview into a brief (no model yet)
    plan        the commander reads the brief and gives each specialist a first task
    investigate four specialists work in parallel, each with its own read-only tools
    diagnose    the commander weighs their findings: root cause, evidence, the fix
    fix         the remediator turns the fix into one tool call; a human approves it or not
    verify      code watches the alerts until they clear, or gives up
    postmortem  the commander writes it up

The solo mode is the baseline the team is measured against: one agent with every read-only tool
does triage-to-diagnosis alone, then the same fix, verify and postmortem steps.

Every step is checkpointed (state.py), so `resume` continues an interrupted incident.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .agent import AgentRun, extract_json, run_agent
from .audit import AuditLog
from .llm import LLM, LLMError, ToolCall
from .roles import (
    ACTIONS,
    CATEGORIES,
    COMMANDER,
    DIAGNOSIS_FORMAT,
    INVESTIGATORS,
    NOTHING,
    PLAN_FORMAT,
    REMEDIATOR_TOOLS,
    SERVICES,
    SOLO,
    TRIAGE_TOOLS,
    VERIFIER_TOOLS,
)
from .state import INCIDENTS_DIR, Incident, new_id
from .toolbox import Approver, ToolBox, deny_all
from .tracing import Tracer

APP_SERVICES = ("gateway", "orders", "payments", "inventory")
MIN_CONFIDENCE = 0.5  # below this the diagnosis is reported, but nothing is changed
VERIFY_TIMEOUT_S = 300
VERIFY_POLL_S = 15
Progress = Callable[[str], None]


# -- triage ---------------------------------------------------------------------------------


async def triage(incident: Incident, box: ToolBox) -> None:
    tools = box.for_agent("commander", TRIAGE_TOOLS)
    alerts = await tools.call(ToolCall("triage-1", "get_alerts", {}))
    overview = await tools.call(ToolCall("triage-2", "service_overview", {}))
    incident.alerts = (alerts.structured or {}).get("alerts", [])
    parts = []
    if incident.note:
        parts.append(f"Reported: {incident.note}")
    parts += [f"Alerts:\n{alerts.text}", f"Service overview:\n{overview.text}"]
    incident.brief = "\n\n".join(parts)


def firing_services(incident: Incident) -> list[str]:
    return sorted({a.get("service") for a in incident.alerts if a.get("state") == "firing" and a.get("service")})


# -- plan -----------------------------------------------------------------------------------


def default_plan(incident: Incident) -> dict[str, Any]:
    suspects = firing_services(incident) or list(APP_SERVICES)
    names = ", ".join(suspects)
    return {
        "suspects": suspects,
        "metrics": f"Check the health of {names}: errors, latency, versions, restarts, connection pools.",
        "logs": f"Find the most frequent errors in {names} and when they started.",
        "changes": f"Check recent deploys and config changes, and whether every container runs. Suspects: {names}.",
        "runbooks": f"Find runbooks for the firing alerts and for {names}, and past incidents like this one.",
    }


async def make_plan(incident: Incident, llm: LLM, tracer: Tracer) -> None:
    run = await run_agent(
        "commander",
        COMMANDER.system(),
        f"Incident brief:\n{incident.brief}\n\n{PLAN_FORMAT}",
        llm,
        None,
        tracer,
        required=("metrics", "logs", "changes", "runbooks"),
    )
    plan = default_plan(incident)
    if run.data:
        for key in ("metrics", "logs", "changes", "runbooks"):
            if isinstance(run.data.get(key), str) and run.data[key].strip():
                plan[key] = run.data[key].strip()
        if isinstance(run.data.get("suspects"), list):
            plan["suspects"] = [str(s) for s in run.data["suspects"]][:5]
    plan["_run"] = run.to_dict()
    incident.plan = plan


# -- investigate ----------------------------------------------------------------------------


async def investigate(incident: Incident, box: ToolBox, llm: LLM, tracer: Tracer, progress: Progress) -> None:
    pending = [r for r in INVESTIGATORS if r.name not in incident.findings]

    async def one(role) -> None:
        task = f"Incident brief:\n{incident.brief}\n\nYour first task: {incident.plan[role.name]}"
        run = await run_agent(
            role.name, role.system(), task, llm, box.for_agent(role.name, role.tools), tracer,
            max_steps=role.max_steps, required=("summary", "evidence"),
        )
        incident.findings[role.name] = run.to_dict()
        summary = (run.data or {}).get("summary") or run.error or "no findings"
        incident.step(f"{role.name}: {summary}")
        progress(f"{role.name} reported ({len(run.tool_calls)} tool calls): {summary}")

    await asyncio.gather(*(one(r) for r in pending))
    runs = [incident.findings.get(r.name) or {} for r in INVESTIGATORS]
    if all(r.get("stopped") == "llm_error" for r in runs):
        raise LLMError(f"every investigator lost the model: {runs[0].get('error')}")


def findings_text(incident: Incident) -> str:
    parts = []
    for role in INVESTIGATORS:
        run = incident.findings.get(role.name)
        if not run:
            continue
        data = run.get("data") or {"summary": run.get("answer") or run.get("error") or "nothing"}
        parts.append(f"## {role.title}\n{json.dumps(data, indent=1)}")
    return "\n\n".join(parts)


# -- diagnose -------------------------------------------------------------------------------


def normalize_diagnosis(data: dict[str, Any] | None) -> dict[str, Any]:
    """Make the diagnosis safe to act on: known names only, a fix that fits the cause."""
    data = data or {}
    rc = data.get("root_cause") if isinstance(data.get("root_cause"), dict) else {}
    fix = data.get("remediation") if isinstance(data.get("remediation"), dict) else {}
    service = str(rc.get("service") or "unknown").strip().lower()
    if service in ("provider", "payment provider", "payment_provider"):
        service = "payment-provider"
    nothing = service == NOTHING
    category = str(rc.get("category") or "unknown").strip().lower()
    action = str(fix.get("action") or "none").strip().lower()
    fix_service = str(fix.get("service") or fix.get("target") or service).strip().lower()
    if fix_service in ("provider", "payment provider", "payment_provider"):
        fix_service = "payment-provider"
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    evidence = data.get("evidence") if isinstance(data.get("evidence"), list) else []
    if nothing:
        action, category = "none", NOTHING
    return {
        "root_cause": {
            "service": service if service in SERVICES or nothing else "unknown",
            "category": category if category in CATEGORIES or nothing else "unknown",
            "summary": str(rc.get("summary") or ""),
        },
        "evidence": [str(e) for e in evidence][:10],
        "remediation": {
            "action": action if action in ACTIONS else "none",
            "service": fix_service,
            "key": (str(fix["key"]).strip().upper() if fix.get("key") else None),
            "value": (str(fix["value"]).strip() if fix.get("value") not in (None, "") else None),
            "reason": str(fix.get("reason") or rc.get("summary") or "")[:300],
        },
        "confidence": confidence,
    }


async def diagnose(incident: Incident, llm: LLM, tracer: Tracer) -> None:
    task = (
        f"Incident brief:\n{incident.brief}\n\nYour specialists report:\n\n{findings_text(incident)}\n\n"
        "Decide the root cause. A service that fails because something it depends on fails is a victim, "
        f"not the cause. {DIAGNOSIS_FORMAT}"
    )
    run = await run_agent("commander", COMMANDER.system(), task, llm, None, tracer, required=("root_cause", "remediation"))
    if run.stopped == "llm_error":
        raise LLMError(run.error or "the model did not answer")
    incident.diagnosis_run = run.to_dict()
    incident.diagnosis = normalize_diagnosis(run.data)


async def solo(incident: Incident, box: ToolBox, llm: LLM, tracer: Tracer) -> None:
    task = f"Incident brief:\n{incident.brief}\n\nInvestigate it."
    run = await run_agent(
        "solo", SOLO.system(), task, llm, box.for_agent("solo", SOLO.tools), tracer,
        max_steps=SOLO.max_steps, required=("root_cause", "remediation"),
    )
    if run.stopped == "llm_error":
        raise LLMError(run.error or "the model did not answer")
    incident.diagnosis_run = run.to_dict()
    incident.diagnosis = normalize_diagnosis(run.data)


# -- fix ------------------------------------------------------------------------------------


class FixError(ValueError):
    pass


def fix_call(diagnosis: dict[str, Any]) -> ToolCall | None:
    """The one tool call that carries out the diagnosis's fix, or None for escalate / none."""
    fix = diagnosis["remediation"]
    action, service, reason = fix["action"], fix["service"], fix["reason"] or "fix the incident"
    if action in ("escalate", "none"):
        return None
    if service not in SERVICES or service == "payment-provider":
        raise FixError(f"cannot {action} {service!r}: not a service we run")
    if action in ("rollback", "revert_config", "set_config") and service not in APP_SERVICES:
        raise FixError(f"{action} works on {', '.join(APP_SERVICES)}, not {service}")
    if action == "rollback":
        return ToolCall("fix", "rollback_service", {"service": service, "reason": reason})
    if action in ("revert_config", "set_config"):
        if not fix["key"]:
            raise FixError(f"{action} needs the setting's name")
        value = "" if action == "revert_config" else fix["value"]
        if value is None:
            raise FixError("set_config needs the new value")
        return ToolCall("fix", "update_config", {"service": service, "key": fix["key"], "value": value, "reason": reason})
    tool = {"restart": "restart_service", "start": "start_service"}[action]
    return ToolCall("fix", tool, {"service": service, "reason": reason})


async def apply_fix(incident: Incident, box: ToolBox, min_confidence: float = MIN_CONFIDENCE) -> None:
    d = incident.diagnosis
    if d["remediation"]["action"] not in ("escalate", "none") and d["confidence"] < min_confidence:
        incident.remediation = {
            "action": d["remediation"]["action"], "applied": False, "call": None,
            "error": f"confidence {d['confidence']:.2f} is below {min_confidence}: nothing changed, a human should look",
        }
        incident.status = "diagnosed"
        return
    try:
        call = fix_call(incident.diagnosis)
    except FixError as exc:
        incident.remediation = {"action": incident.diagnosis["remediation"]["action"], "applied": False, "error": str(exc)}
        incident.status = "failed"
        return
    if call is None:
        action = incident.diagnosis["remediation"]["action"]
        incident.remediation = {"action": action, "applied": False, "call": None}
        incident.status = "escalated" if action == "escalate" else "diagnosed"
        return
    outcome = await box.for_agent("remediator", REMEDIATOR_TOOLS).call(call)
    incident.remediation = {
        "action": incident.diagnosis["remediation"]["action"],
        "call": {"tool": call.name, "args": call.args},
        "approved": outcome.approved,
        "applied": not outcome.is_error,
        "result": outcome.text[:1000],
    }
    if outcome.is_error:
        incident.status = "refused" if outcome.approved is False else "failed"
    else:
        incident.status = "fixing"


# -- verify ---------------------------------------------------------------------------------


async def verify(incident: Incident, box: ToolBox, timeout_s: float, poll_s: float = VERIFY_POLL_S) -> None:
    tools = box.for_agent("verifier", VERIFIER_TOOLS)
    started = time.monotonic()
    checks = 0
    while True:
        checks += 1
        outcome = await tools.call(ToolCall("verify", "get_alerts", {}))
        firing = [a for a in (outcome.structured or {}).get("alerts", []) if a.get("state") == "firing"]
        elapsed = round(time.monotonic() - started, 1)
        if not outcome.is_error and not firing:
            incident.recovery = {"recovered": True, "seconds": elapsed, "checks": checks}
            incident.status = "resolved"
            return
        if elapsed >= timeout_s:
            incident.recovery = {
                "recovered": False, "seconds": elapsed, "checks": checks,
                "still_firing": [f"{a.get('name')}({a.get('service')})" for a in firing],
            }
            incident.status = "unresolved"
            return
        await asyncio.sleep(poll_s)


# -- postmortem -----------------------------------------------------------------------------


def postmortem_markdown(incident: Incident, summary: str, follow_ups: list[str]) -> str:
    """The postmortem's structure and facts come from the incident record; only the summary and
    the follow-ups are written by the model. (Small models asked for a whole document tend to
    echo the facts back or invent new ones.)"""
    d = incident.diagnosis or {}
    rc, fix = d.get("root_cause", {}), d.get("remediation", {})
    r = incident.remediation or {}
    alerts = [f"{a.get('name')} on {a.get('service')}" for a in incident.alerts if a.get("state") == "firing"]
    if r.get("call"):
        did = f"Ran `{r['call']['tool']}` on {r['call']['args'].get('service')} (approved: {r.get('approved')}, applied: {r.get('applied')})."
    elif fix.get("action") == "escalate":
        did = f"Escalated to the owner of {fix.get('service')}: nothing inside our system fixes it."
    else:
        did = r.get("error") or "No change was made."
    if incident.recovery:
        rec = incident.recovery
        did += (f" The alerts cleared {rec['seconds']} s later." if rec.get("recovered")
                else f" The alerts had not cleared after {rec['seconds']} s: {', '.join(rec.get('still_firing', []))}.")
    lines = [
        f"# Postmortem: incident {incident.id}",
        "",
        "## Summary",
        summary.strip() or rc.get("summary") or "unknown",
        "",
        "## Impact",
        f"Alerts: {', '.join(alerts) or 'none firing at triage'}." + (f" Reported: {incident.note}" if incident.note else ""),
        "",
        "## Root cause",
        f"**{rc.get('service', 'unknown')}** ({rc.get('category', 'unknown')}): {rc.get('summary') or 'unknown'}",
        "",
        *[f"- {e}" for e in d.get("evidence", [])],
        "",
        "## What we did",
        did,
        "",
        "## Timeline (UTC)",
        *[f"- {p}" for p in incident.progress],
        "",
        "## Follow-ups",
        *([f"- {f}" for f in follow_ups] or ["- unknown"]),
        "",
        f"_Status: {incident.status}. Diagnosis confidence {d.get('confidence', 'unknown')}. "
        f"Written by the {incident.mode} ({incident.model})._",
    ]
    return "\n".join(lines)


async def write_postmortem(incident: Incident, llm: LLM, tracer: Tracer) -> None:
    facts = {
        "status": incident.status,
        "alerts": [f"{a.get('name')} on {a.get('service')} ({a.get('state')})" for a in incident.alerts],
        "diagnosis": incident.diagnosis,
        "remediation": incident.remediation,
        "recovery": incident.recovery,
    }
    task = (
        "This incident is over. From these facts only, write its summary for the postmortem and up to three "
        'follow-ups that would stop it happening again. Answer with only this JSON object: {"summary": "two or '
        'three plain sentences: what broke, why, and how it ended", "follow_ups": ["..."]}\n\n'
        f"{json.dumps(facts, indent=1, default=str)}"
    )
    run = await run_agent("commander", COMMANDER.system(), task, llm, None, tracer, required=("summary",))
    data = run.data or {}
    summary = data.get("summary") if isinstance(data.get("summary"), str) else ""
    follow_ups = [str(f) for f in data.get("follow_ups", []) if isinstance(f, str | int | float)][:3] if isinstance(data.get("follow_ups"), list) else []
    incident.postmortem = postmortem_markdown(incident, summary, follow_ups)
    (incident.dir / "postmortem.md").write_text(incident.postmortem + "\n", encoding="utf-8")


# -- the whole incident ---------------------------------------------------------------------


async def respond(
    incident: Incident,
    box: ToolBox,
    llm: LLM,
    tracer: Tracer,
    *,
    fix: bool = True,
    verify_timeout_s: float = VERIFY_TIMEOUT_S,
    postmortem: bool = True,
    progress: Progress = lambda message: None,
) -> Incident:
    def say(message: str) -> None:
        incident.step(message)
        progress(message)

    with tracer.span("incident", incident=incident.id, mode=incident.mode, model=llm.name):
        if "triage" not in incident.done:
            await triage(incident, box)
            incident.finish("triage")
            say(f"triage: firing on {', '.join(firing_services(incident)) or 'nothing'}")
        if not firing_services(incident) and not incident.note:
            # Nothing is firing and nobody reported anything: there is no incident to work on,
            # and an agent told to find a problem tends to invent one.
            incident.status = "no_incident"
            say("no alert is firing and nothing was reported: no incident")
            incident.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
            incident.save()
            return incident
        if incident.mode == "solo":
            if "diagnose" not in incident.done:
                say("solo agent investigating")
                await solo(incident, box, llm, tracer)
                incident.finish("diagnose")
        else:
            if "plan" not in incident.done:
                await make_plan(incident, llm, tracer)
                incident.finish("plan")
                say(f"plan: suspects {', '.join(incident.plan['suspects'])}")
            if "investigate" not in incident.done:
                say("four specialists investigating in parallel")
                await investigate(incident, box, llm, tracer, progress)
                incident.finish("investigate")
            if "diagnose" not in incident.done:
                await diagnose(incident, llm, tracer)
                incident.finish("diagnose")
        d = incident.diagnosis
        incident.status = "diagnosed"
        say(
            f"diagnosis: {d['root_cause']['service']} / {d['root_cause']['category']} "
            f"(confidence {d['confidence']:.1f}); fix: {d['remediation']['action']} {d['remediation']['service']}"
        )
        if fix and "fix" not in incident.done:
            await apply_fix(incident, box)
            incident.finish("fix")
            r = incident.remediation
            say(f"fix: {r.get('call') or r['action']} -> {incident.status}" + (f" ({r['error']})" if r.get("error") else ""))
        if fix and incident.status == "fixing" and "verify" not in incident.done:
            say("verifying: waiting for the alerts to clear")
            await verify(incident, box, verify_timeout_s)
            incident.finish("verify")
            say(f"verify: {incident.status} after {incident.recovery['seconds']} s")
        if postmortem and "postmortem" not in incident.done:
            await write_postmortem(incident, llm, tracer)
            incident.finish("postmortem")
            say("postmortem written")
    incident.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
    incident.save()
    return incident


@asynccontextmanager
async def session(
    incident: Incident,
    approver: Approver = deny_all,
    otlp_endpoint: str | None = None,
    servers: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[ToolBox, Tracer]]:
    """The ToolBox and Tracer of one incident, writing into its folder."""
    incident.dir.mkdir(parents=True, exist_ok=True)
    tracer = Tracer(incident.dir / "events.jsonl", otlp_endpoint=otlp_endpoint, trace_id=incident.trace_id)
    incident.trace_id = tracer.trace_id
    audit = AuditLog(incident.dir / "audit.jsonl")
    try:
        async with ToolBox.connect(approver=approver, audit=audit, tracer=tracer, servers=servers) as box:
            yield box, tracer
    finally:
        if error := tracer.export():
            tracer.event("warning", message=error)


def open_incident(mode: str, model: str, note: str | None = None, root: Path = INCIDENTS_DIR) -> Incident:
    if mode not in ("team", "solo"):
        raise ValueError("mode must be team or solo")
    incident = Incident(id=new_id(), mode=mode, model=model, created_at=datetime.now(UTC).isoformat(timespec="seconds"), note=note, root=root)
    incident.save()
    return incident


async def run_incident(
    incident: Incident,
    llm: LLM,
    *,
    approver: Approver = deny_all,
    fix: bool = True,
    verify_timeout_s: float = VERIFY_TIMEOUT_S,
    postmortem: bool = True,
    otlp_endpoint: str | None = None,
    servers: dict[str, Any] | None = None,
    progress: Progress = lambda message: None,
) -> Incident:
    try:
        async with session(incident, approver, otlp_endpoint, servers) as (box, tracer):
            return await respond(
                incident, box, llm, tracer, fix=fix, verify_timeout_s=verify_timeout_s, postmortem=postmortem, progress=progress
            )
    except BaseException as exc:
        leaf = _single(exc)
        if isinstance(leaf, Exception):
            incident.status, incident.error = "failed", f"{type(leaf).__name__}: {leaf}"
            incident.save()
        if leaf is not exc:
            raise leaf from None
        raise


def _single(exc: BaseException) -> BaseException:
    """The one real error inside nested exception groups (the MCP clients' task groups wrap
    whatever goes wrong inside them), or the group itself when it holds several."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


__all__ = ["AgentRun", "extract_json", "open_incident", "respond", "run_incident", "fix_call", "normalize_diagnosis"]
