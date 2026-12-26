"""Load and validate the scenario files in chaos/scenarios/."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from stackctl.core import APP_SERVICES, RELEASES

from .actions import ACTIONS, SWITCH_PORTS

SCENARIO_DIR = Path(__file__).parent / "scenarios"
ALERT_NAMES = ("HighErrorRate", "HighLatency", "ServiceDown")
CATEGORIES = (
    "bad_deploy",
    "bad_config",
    "dependency_latency",
    "dependency_down",
    "resource_exhaustion",
)


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    description: str
    inject: list[dict[str, Any]]
    revert: list[dict[str, Any]]
    expected_alerts: list[str]
    expected_services: list[str]
    within_seconds: int
    ground_truth: dict[str, Any]
    path: Path


def _action_problems(action: Any, where: str) -> list[str]:
    if not isinstance(action, dict) or len(action) != 1:
        return [f"{where}: each step needs exactly one action ({', '.join(ACTIONS)})"]
    ((kind, args),) = action.items()
    if kind not in ACTIONS:
        return [f"{where}: unknown action {kind!r}"]
    if not isinstance(args, dict) or "service" not in args:
        return [f"{where}: {kind} needs a service"]
    service = args["service"]
    problems = []
    if kind in ("deploy", "config") and service not in APP_SERVICES:
        problems.append(f"{where}: {kind} works on {', '.join(APP_SERVICES)}, not {service!r}")
    if kind == "deploy" and args.get("version") not in RELEASES:
        problems.append(f"{where}: deploy version must be one of {', '.join(RELEASES)}")
    if kind == "config" and "key" not in args:
        problems.append(f"{where}: config needs a key")
    if kind in ("fault", "fault_reset") and service not in SWITCH_PORTS:
        problems.append(f"{where}: no chaos switches on {service!r}")
    if kind == "fault" and not isinstance(args.get("set"), dict):
        problems.append(f"{where}: fault needs a `set` mapping of switches")
    if kind == "traffic":
        if service != "gateway":
            problems.append(f"{where}: traffic goes through the gateway")
        if not isinstance(args.get("count", 10), int) or not 1 <= args.get("count", 10) <= 500:
            problems.append(f"{where}: traffic count must be a whole number from 1 to 500")
    return problems


def problems_in(data: Any, path: Path) -> list[str]:
    if not isinstance(data, dict):
        return ["the file must hold a mapping"]
    problems = [f"missing {key!r}" for key in ("id", "title", "description", "inject", "revert", "expect", "ground_truth") if key not in data]
    if problems:
        return problems
    if data["id"] != path.stem:
        problems.append(f"id {data['id']!r} must match the file name {path.stem!r}")
    for section in ("inject", "revert"):
        steps = data[section]
        if not isinstance(steps, list) or not steps:
            problems.append(f"{section} needs at least one step")
            continue
        for i, step in enumerate(steps):
            problems += _action_problems(step, f"{section}[{i}]")
    expect = data["expect"]
    alerts = expect.get("alerts") or []
    if not alerts or not set(alerts) <= set(ALERT_NAMES):
        problems.append(f"expect.alerts must list some of {', '.join(ALERT_NAMES)}")
    if not set(expect.get("services") or []) <= set(APP_SERVICES):
        problems.append("expect.services can only name services that have alerts")
    if not isinstance(expect.get("within_seconds"), int):
        problems.append("expect.within_seconds must be a whole number")
    truth = data["ground_truth"]
    cause = truth.get("root_cause") or {}
    if not cause.get("service") or not cause.get("summary"):
        problems.append("ground_truth.root_cause needs service and summary")
    if cause.get("category") not in CATEGORIES:
        problems.append(f"ground_truth.root_cause.category must be one of {', '.join(CATEGORIES)}")
    if not (truth.get("remediation") or {}).get("correct"):
        problems.append("ground_truth.remediation.correct needs at least one fix")
    return problems


def load(path: Path) -> Scenario:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    problems = problems_in(data, path)
    if problems:
        raise ScenarioError(f"{path.name}: " + "; ".join(problems))
    expect = data["expect"]
    return Scenario(
        id=data["id"],
        title=data["title"],
        description=" ".join(data["description"].split()),
        inject=data["inject"],
        revert=data["revert"],
        expected_alerts=list(expect["alerts"]),
        expected_services=list(expect.get("services") or []),
        within_seconds=expect["within_seconds"],
        ground_truth=data["ground_truth"],
        path=path,
    )


def load_all() -> list[Scenario]:
    return [load(path) for path in sorted(SCENARIO_DIR.glob("*.yaml"))]


def get(scenario_id: str) -> Scenario:
    path = SCENARIO_DIR / f"{scenario_id}.yaml"
    if not path.exists():
        known = ", ".join(s.id for s in load_all())
        raise ScenarioError(f"no scenario {scenario_id!r}; known: {known}")
    return load(path)
