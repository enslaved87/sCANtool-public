"""Last-used adapter / UI prefs. Lives in Documents, never next to source."""

from __future__ import annotations

import json
from typing import Any

from scantool_public.paths import PREFS_PATH, ensure_user_dirs

_DEFAULTS: dict[str, Any] = {
    "adapter_kind": "demo",
    "adapter_interface": "demo",
    "adapter_channel": "0",
    "bitrate": 500_000,
    "datalog_hz": 5.0,
    "datalog_preset": "engine",
}


def _coerce(key: str, value: Any) -> Any:
    """Value in the type the program expects, or the default.

    2026-12-28: a wrong type in prefs.json (a hand edit, a damaged file)
    raised ValueError while the main window was built, on every start.
    """
    if key not in _DEFAULTS:
        return value
    default = _DEFAULTS[key]
    try:
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int):
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                return default
            return int(value)
        if isinstance(default, float):
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                return default
            out = float(value)
            return out if out == out and out not in (float("inf"), float("-inf")) else default
        if isinstance(default, str):
            return value if isinstance(value, str) else str(value)
    except (TypeError, ValueError):
        return default
    return value


def load_prefs() -> dict[str, Any]:
    doc = dict(_DEFAULTS)
    try:
        if PREFS_PATH.is_file():
            raw = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, value in raw.items():
                    doc[key] = _coerce(key, value)
    except Exception:
        return dict(_DEFAULTS)
    return doc


def save_prefs(update: dict[str, Any]) -> dict[str, Any]:
    doc = load_prefs()
    doc.update(update)
    try:
        ensure_user_dirs()
        PREFS_PATH.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass
    return doc


def adapter_key(spec: dict) -> tuple[str, str, str]:
    return (
        str(spec.get("kind") or ""),
        str(spec.get("interface") or spec.get("kind") or ""),
        str(spec.get("channel") if spec.get("channel") is not None else ""),
    )


def match_adapter(adapters: list[dict], prefs: dict[str, Any]) -> int:
    """Index of the remembered adapter, or 0 (Demo) if it is not plugged in."""
    want = (
        str(prefs.get("adapter_kind") or ""),
        str(prefs.get("adapter_interface") or prefs.get("adapter_kind") or ""),
        str(prefs.get("adapter_channel") if prefs.get("adapter_channel") is not None else ""),
    )
    if not want[0] or want[0] == "demo":
        return 0
    for i, spec in enumerate(adapters):
        if adapter_key(spec) == want:
            return i
    return 0
