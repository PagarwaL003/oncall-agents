"""Run the stack and record every deploy and config change, like a small release system.

The change history (stack/state/changes.jsonl) is something agents may read later, the way an
on-call engineer checks recent releases. Infrastructure failures that are not changes (Redis
stopping, for example) never go through record_change.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
STACK_DIR = ROOT / "stack"
SHOP_DIR = ROOT / "shop"
COMPOSE_FILE = STACK_DIR / "docker-compose.yml"
STATE_DIR = STACK_DIR / "state"
DEPLOY_ENV = STATE_DIR / "deploy.env"
CHANGES = STATE_DIR / "changes.jsonl"

APP_SERVICES = ("gateway", "orders", "payments", "inventory")
IMAGE = "oncall-shop"
RELEASES = ("1.0.0", "1.1.0")
DEFAULT_VERSION = "1.0.0"
CONFIG_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")


class StackError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ------------------------------------------------------------------ env files


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def write_env(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{key}={value}\n" for key, value in sorted(values.items())), encoding="utf-8")


def version_key(service: str) -> str:
    return f"{service.upper()}_VERSION"


def ensure_state() -> None:
    """Create stack/state/deploy.env with every service at the default version, if missing."""
    values = read_env(DEPLOY_ENV)
    missing = {version_key(s): DEFAULT_VERSION for s in APP_SERVICES if version_key(s) not in values}
    if missing or not DEPLOY_ENV.exists():
        write_env(DEPLOY_ENV, {**values, **missing})


def current_version(service: str) -> str:
    return read_env(DEPLOY_ENV).get(version_key(service), DEFAULT_VERSION)


def service_env_path(service: str) -> Path:
    return STATE_DIR / f"{service}.env"


def current_config(service: str) -> dict[str, str]:
    return read_env(service_env_path(service))


# ------------------------------------------------------------------ change history


def record_change(kind: str, service: str, *, actor: str, **details: Any) -> dict[str, Any]:
    entry = {"ts": now_iso(), "kind": kind, "service": service, "actor": actor, **details}
    CHANGES.parent.mkdir(parents=True, exist_ok=True)
    with CHANGES.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def read_changes(limit: int | None = None) -> list[dict[str, Any]]:
    if not CHANGES.exists():
        return []
    entries = [json.loads(line) for line in CHANGES.read_text(encoding="utf-8").splitlines() if line.strip()]
    return entries[-limit:] if limit else entries


# ------------------------------------------------------------------ docker


def run(cmd: list[str], *, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(cmd, text=True, capture_output=capture, encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise StackError(f"command failed ({result.returncode}): {' '.join(cmd)}\n{detail}".rstrip())
    return result


def compose(*args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    ensure_state()
    base = ["docker", "compose", "--project-directory", str(STACK_DIR), "-f", str(COMPOSE_FILE)]
    return run([*base, "--env-file", str(DEPLOY_ENV), *args], capture=capture, check=check)


def _check_app_service(service: str) -> None:
    if service not in APP_SERVICES:
        raise StackError(f"unknown service {service!r}; choose one of {', '.join(APP_SERVICES)}")


# ------------------------------------------------------------------ operations


def build() -> None:
    tags = [arg for release in RELEASES for arg in ("-t", f"{IMAGE}:{release}")]
    run(["docker", "build", *tags, str(SHOP_DIR)])


def up() -> None:
    compose("up", "-d", "--remove-orphans")


def down(*, wipe: bool = False) -> None:
    compose("down", *(["--volumes"] if wipe else []))


def deploy(service: str, version: str, *, actor: str, note: str | None = None) -> dict[str, Any] | None:
    """Switch a service to another release. Returns the change entry, or None if nothing changed."""
    _check_app_service(service)
    if version not in RELEASES:
        raise StackError(f"unknown release {version!r}; built releases: {', '.join(RELEASES)}")
    before = current_version(service)
    if before == version:
        return None
    values = read_env(DEPLOY_ENV)
    write_env(DEPLOY_ENV, {**values, version_key(service): version})
    try:
        compose("up", "-d", "--no-deps", service)
    except StackError:
        write_env(DEPLOY_ENV, values)
        raise
    return record_change("deploy", service, actor=actor, before=before, after=version, note=note)


def set_config(
    service: str, key: str, value: str | None, *, actor: str, note: str | None = None
) -> dict[str, Any] | None:
    """Set (or with value=None, remove) one config variable and recreate the service."""
    _check_app_service(service)
    if not CONFIG_KEY.match(key):
        raise StackError(f"config keys are UPPER_SNAKE_CASE, got {key!r}")
    path = service_env_path(service)
    values = read_env(path)
    before = values.get(key)
    if before == value:
        return None
    updated = dict(values)
    if value is None:
        updated.pop(key, None)
    else:
        updated[key] = value
    write_env(path, updated)
    try:
        compose("up", "-d", "--no-deps", "--force-recreate", service)
    except StackError:
        write_env(path, values)
        raise
    return record_change("config", service, actor=actor, key=key, before=before, after=value, note=note)


def restart(service: str, *, actor: str | None = None, note: str | None = None) -> dict[str, Any] | None:
    compose("restart", service)
    return record_change("restart", service, actor=actor, note=note) if actor else None


def start(service: str, *, actor: str | None = None, note: str | None = None) -> dict[str, Any] | None:
    compose("start", service)
    return record_change("start", service, actor=actor, note=note) if actor else None


def stop(service: str, *, actor: str | None = None, note: str | None = None) -> dict[str, Any] | None:
    compose("stop", service)
    return record_change("stop", service, actor=actor, note=note) if actor else None


def status() -> list[dict[str, str]]:
    result = compose("ps", "--all", "--format", "json", capture=True)
    text = result.stdout.strip()
    if not text:
        return []
    rows = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]
    return [
        {
            "service": row.get("Service", ""),
            "state": row.get("State", ""),
            "health": row.get("Health", "") or "",
            "image": row.get("Image", ""),
            "status": row.get("Status", ""),
        }
        for row in sorted(rows, key=lambda r: r.get("Service", ""))
    ]
