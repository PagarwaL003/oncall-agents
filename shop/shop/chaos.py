"""Switches that the chaos tool flips to inject faults.

This is test machinery, not part of the shop. Its requests are left out of logs, metrics and
traces (see telemetry.QUIET_PATHS), so agents can only find a fault through its symptoms.
"""

import hmac
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Header, HTTPException

from . import settings

_defaults: dict[str, Any] = {}
_state: dict[str, Any] = {}
_reset_hooks: list[Callable[[], None]] = []

router = APIRouter(prefix="/__chaos", include_in_schema=False)


def register(**defaults: Any) -> None:
    """Declare the switches a service supports, with their normal values."""
    _defaults.update(defaults)
    _state.update(defaults)


def get(name: str) -> Any:
    return _state[name]


def on_reset(fn: Callable[[], None]) -> Callable[[], None]:
    """Run fn when the switches are reset (for example, to release leaked resources)."""
    _reset_hooks.append(fn)
    return fn


def _authorize(token: str | None) -> None:
    if not hmac.compare_digest(token or "", settings.CHAOS_TOKEN):
        raise HTTPException(status_code=403, detail="bad chaos token")


@router.get("")
def show(x_chaos_token: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_chaos_token)
    return dict(_state)


@router.put("")
def update(changes: dict[str, Any], x_chaos_token: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_chaos_token)
    unknown = sorted(set(changes) - set(_defaults))
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown switches {unknown}; known: {sorted(_defaults)}")
    _state.update(changes)
    return dict(_state)


@router.delete("")
def reset(x_chaos_token: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_chaos_token)
    _state.clear()
    _state.update(_defaults)
    for hook in _reset_hooks:
        hook()
    return dict(_state)
