#!/usr/bin/env python3
"""Official Claude Code `statusLine` sidecar hook for QuotaHUD.

Reads the official JSON payload Claude Code pipes to `stdin`, atomically caches
`rate_limits` (`five_hour` and `seven_day`) to `<script_dir>/data/claude.json`,
and prints a compact one-line status bar back to Claude Code.

Zero network calls, zero credential reads, zero ban risk.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

CACHE_PATH = Path(__file__).resolve().parent / "data" / "claude.json"


def _load_existing() -> dict[str, Any]:
    """Read previously cached Claude status metadata if present."""
    if not CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write(payload: dict[str, Any]) -> None:
    """Atomically persist JSON to the cache path."""
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="claude_", suffix=".tmp", dir=str(CACHE_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(tmp_name, CACHE_PATH)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _extract_rate_limits(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Extract official `rate_limits` block when present in statusLine input."""
    rl = raw.get("rate_limits")
    if isinstance(rl, dict) and ("five_hour" in rl or "seven_day" in rl):
        return rl
    return None


def _format_status_line(raw: dict[str, Any], rate_limits: dict[str, Any] | None) -> str:
    """Render a compact status bar line for Claude Code's TUI footer."""
    parts: list[str] = []
    model_info = raw.get("model")
    if isinstance(model_info, dict):
        name = model_info.get("display_name") or model_info.get("id")
        if name:
            parts.append(str(name))
    elif isinstance(model_info, str) and model_info:
        parts.append(model_info)

    ctx = raw.get("context_window")
    if isinstance(ctx, dict) and isinstance(ctx.get("used_percentage"), (int, float)):
        parts.append(f"ctx {ctx['used_percentage']:.0f}%")

    if isinstance(rate_limits, dict):
        rl_parts: list[str] = []
        five = rate_limits.get("five_hour")
        if isinstance(five, dict) and isinstance(five.get("used_percentage"), (int, float)):
            rl_parts.append(f"5h {five['used_percentage']:.0f}%")
        seven = rate_limits.get("seven_day")
        if isinstance(seven, dict) and isinstance(seven.get("used_percentage"), (int, float)):
            rl_parts.append(f"7d {seven['used_percentage']:.0f}%")
        if rl_parts:
            parts.append(" ".join(rl_parts))

    return " | ".join(parts) if parts else "Claude"


def main() -> int:
    """Consume statusLine JSON from stdin, update local cache, emit footer text."""
    try:
        raw_text = sys.stdin.read()
        raw = json.loads(raw_text) if raw_text.strip() else {}
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}

    existing = _load_existing()
    rate_limits = _extract_rate_limits(raw)
    if rate_limits is not None:
        _atomic_write(
            {
                "updated_at": time.time(),
                "rate_limits": rate_limits,
                "model": raw.get("model"),
            }
        )
    else:
        rate_limits = existing.get("rate_limits")

    print(_format_status_line(raw, rate_limits))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
