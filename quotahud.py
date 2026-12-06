#!/usr/bin/env python3
"""Cross-platform AI CLI quota HUD & live pixel-animator stage (Gemini, Codex, Claude).

Uses only official local interfaces plus Python stdlib + Pillow:
- Gemini: `agy usage --json` (live official CLI subcommand)
- Codex:  `codex app-server` JSON-RPC `account/rateLimits/read` (live official
          protocol, with read-only fallback to `~/.codex/sessions/**/*.jsonl`)
- Claude: `data/claude.json` populated passively by the official Claude Code
          `statusLine` hook (`claude_statusline_hook.py`) — zero unofficial
          OAuth calls and zero ban/429 risk.

Always displays USED % with a 3-signal aviation-style progress bar:
- `█` current used %
- `│` target pace line (where you should be now to utilize 100% by reset)
- `▒◆` / `»` projected end-of-window landing spot at current burn rate
"""
from __future__ import annotations

__version__ = "0.1.3"

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import webbrowser

# Ensure sibling module import works even when invoked via symlink (~/.local/bin/quotahud).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import history_store  # noqa: E402
import i18n  # noqa: E402
import sprite_stage  # noqa: E402
import storage  # noqa: E402

SPRITES_DIR = _SCRIPT_DIR / "sprites"
DATA_DIR = _SCRIPT_DIR / "data"
CLAUDE_CACHE_PATH = DATA_DIR / "claude.json"
LEGACY_CLAUDE_CACHE_PATH = Path.home() / ".cache" / "quotahud" / "claude.json"
WINDOW_POS_PATH = DATA_DIR / "window_pos.json"
LAST_SNAPSHOT_PATH = DATA_DIR / "last_snapshot.json"

WINDOW_TITLE = "QuotaHUD"
FIVE_HOURS_SECS = 5 * 3600
SEVEN_DAYS_SECS = 7 * 86400
EARLY_5H_SECS = 20 * 60
EARLY_7D_SECS = 6 * 3600

ANSI_RESET = "\x1b[0m"
ANSI_BOLD = "\x1b[1m"
ANSI_DIM = "\x1b[2m"
ANSI_CYAN = "\x1b[36m"
ANSI_BRIGHT_CYAN = "\x1b[96m"
ANSI_GREEN = "\x1b[32m"
ANSI_BRIGHT_GREEN = "\x1b[92m"
ANSI_YELLOW = "\x1b[33m"
ANSI_BRIGHT_YELLOW = "\x1b[93m"
ANSI_RED = "\x1b[31m"
ANSI_BRIGHT_RED = "\x1b[91m"
ANSI_MAGENTA = "\x1b[95m"
ANSI_WHITE = "\x1b[97m"


@dataclass
class WindowQuota:
    """Normalized quota window (e.g. 5h or 7d)."""

    label: str
    used_pct: float
    resets_at: float | None  # UNIX timestamp in seconds, or None if idle/unknown
    duration_seconds: int


@dataclass
class ProviderQuota:
    """Normalized quota block for one provider or model group."""

    name: str
    windows: list[WindowQuota]
    source: str
    updated_at: float | None = None
    plan: str | None = None
    error: str | None = None


@dataclass
class PaceAnalysis:
    """Computed pacing and projection metrics for one quota window."""

    state: str  # "unused", "early", "burn", "pace", "fast", "cap", "unknown"
    time_pct: float | None
    pace: float | None
    est_pct: float | None
    remaining_secs: float | None
    hit_secs: float | None = None  # estimated seconds until 100% at current pace (if hitting before reset)


def _enable_windows_ansi() -> None:
    """Enable VT100 ANSI escape processing on legacy Windows consoles."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _set_windows_timer_resolution(enable: bool) -> None:
    """Request 1 ms Windows multimedia timer granularity so 70-90 ms frames stay steady."""
    if os.name != "nt":
        return
    try:
        import ctypes

        winmm = ctypes.windll.winmm
        if enable:
            winmm.timeBeginPeriod(1)
        else:
            winmm.timeEndPeriod(1)
    except Exception:
        pass


def _load_saved_window_pos() -> tuple[int, int] | None:
    """Load persisted (x, y) window coordinates if valid."""
    if not WINDOW_POS_PATH.exists():
        return None
    try:
        data = json.loads(WINDOW_POS_PATH.read_text(encoding="utf-8"))
        x, y = data.get("x"), data.get("y")
        if isinstance(x, int) and isinstance(y, int):
            return (x, y)
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return None


def _save_window_pos(x: int, y: int) -> None:
    """Persist (x, y) window coordinates to local cache."""
    try:
        WINDOW_POS_PATH.parent.mkdir(parents=True, exist_ok=True)
        WINDOW_POS_PATH.write_text(json.dumps({"x": int(x), "y": int(y)}) + "\n", encoding="utf-8")
    except OSError:
        pass


class _WindowsBorderlessHelper:
    """Locks fixed size, restores saved position, and enables client-area dragging on Windows."""

    def __init__(self, title: str = WINDOW_TITLE) -> None:
        self._title = title
        self._hwnd: int = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Locate the terminal window, lock its size, restore position, and start drag watcher."""
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            # Ensure 1:1 physical pixel coordinates on high-DPI / multi-monitor setups.
            try:
                user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
            except Exception:
                pass

            hwnd = 0
            for _ in range(15):
                hwnd = user32.FindWindowW("CASCADIA_HOSTING_WINDOW_CLASS", self._title)
                if hwnd:
                    break
                hwnd = user32.FindWindowW(None, self._title)
                if hwnd:
                    break
                time.sleep(0.05)

            if not hwnd:
                return
            self._hwnd = hwnd

            GWL_STYLE = -16
            WS_MAXIMIZEBOX = 0x00010000
            WS_THICKFRAME = 0x00040000
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020

            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            new_style = style & ~(WS_THICKFRAME | WS_MAXIMIZEBOX)
            if new_style != style:
                user32.SetWindowLongW(hwnd, GWL_STYLE, new_style)
                user32.SetWindowPos(
                    hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED
                )

            saved = _load_saved_window_pos()
            if saved is not None:
                sx, sy = saved
                vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
                vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
                vw = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
                vh = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
                if vx - 200 <= sx <= vx + vw - 80 and vy - 40 <= sy <= vy + vh - 60:
                    user32.SetWindowPos(hwnd, 0, sx, sy, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

            self._thread = threading.Thread(target=self._drag_loop, daemon=True)
            self._thread.start()
        except Exception:
            pass

    def _drag_loop(self) -> None:
        """Allow dragging the borderless terminal by holding left mouse button anywhere inside it."""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        VK_LBUTTON = 0x01
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004

        pt = wintypes.POINT()
        rect = wintypes.RECT()
        was_down = False
        dragging = False
        start_cx = start_cy = 0
        start_wx = start_wy = 0
        last_wx = last_wy = 0

        while not self._stop.is_set():
            down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
            if down and not was_down:
                if user32.GetForegroundWindow() == self._hwnd:
                    if user32.GetCursorPos(ctypes.byref(pt)) and user32.GetWindowRect(self._hwnd, ctypes.byref(rect)):
                        if rect.left <= pt.x <= rect.right and rect.top <= pt.y <= rect.bottom:
                            dragging = True
                            start_cx, start_cy = pt.x, pt.y
                            start_wx, start_wy = rect.left, rect.top
                            last_wx, last_wy = start_wx, start_wy
            elif down and dragging:
                if user32.GetCursorPos(ctypes.byref(pt)):
                    nx = start_wx + (pt.x - start_cx)
                    ny = start_wy + (pt.y - start_cy)
                    if nx != last_wx or ny != last_wy:
                        user32.SetWindowPos(self._hwnd, 0, nx, ny, 0, 0, SWP_NOSIZE | SWP_NOZORDER)
                        last_wx, last_wy = nx, ny
            elif not down and dragging:
                dragging = False
                _save_window_pos(last_wx, last_wy)

            was_down = down
            time.sleep(0.004 if dragging else 0.012)

    def stop(self) -> None:
        """Stop the drag watcher thread cleanly."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.3)


def _parse_iso_ts(raw: str | None) -> float | None:
    """Parse an ISO-8601 UTC timestamp string into a UNIX epoch float."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    ts = dt.timestamp()
    # Treat UNIX epoch 0 (1970-01-01T00:00:00Z) as untouched / no active timer.
    return None if ts <= 1.0 else ts


def _clamp_pct(value: float) -> float:
    """Clamp percentage value strictly into [0.0, 100.0]."""
    return max(0.0, min(100.0, float(value)))


def _resolve_cli(name: str) -> str | None:
    """Locate an executable on PATH across Windows and Linux."""
    return shutil.which(name)


def _shorten_agy_group(name: str) -> str:
    """Format AGY group names into clean canonical display labels."""
    lower = name.lower()
    if "gemini" in lower:
        return "Gemini"
    if "claude" in lower or "gpt" in lower or "3p" in lower:
        return "AGY 3P"
    return f"Gemini {name[:8]}"


def _normalize_agent_name(raw: str) -> str:
    """Normalize legacy cached provider names (`AGY Gemini`/`CODEX`/`CLAUDE`) cleanly."""
    lower = (raw or "").strip().lower()
    if "gemini" in lower or lower == "agy":
        return "Gemini"
    if "codex" in lower:
        return "Codex"
    if "claude" in lower:
        return "Claude"
    return raw.strip() or "Unknown"


def fetch_agy(timeout: float = 15.0) -> list[ProviderQuota]:
    """Fetch live 5h/7d quotas via official `agy usage --json`."""
    binary = _resolve_cli("agy")
    if not binary:
        return [ProviderQuota(name="Gemini", windows=[], source="unavailable", error="agy CLI not found on PATH")]

    try:
        proc = subprocess.run(
            [binary, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return [ProviderQuota(name="Gemini", windows=[], source="timeout", error=f"timed out ({int(timeout)}s)")]
    except OSError as exc:
        return [ProviderQuota(name="Gemini", windows=[], source="error", error=str(exc))]

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[:1]
        return [
            ProviderQuota(
                name="Gemini",
                windows=[],
                source="error",
                error=detail[0] if detail else f"exit {proc.returncode}",
            )
        ]

    try:
        payload = json.loads(proc.stdout)
        groups = payload.get("command", {}).get("data", {}).get("groups", [])
    except (json.JSONDecodeError, AttributeError) as exc:
        return [ProviderQuota(name="Gemini", windows=[], source="error", error=f"invalid JSON: {exc}")]

    if not groups:
        return [ProviderQuota(name="Gemini", windows=[], source="live", error="no quota groups returned")]

    now_ts = time.time()
    results: list[ProviderQuota] = []
    for group in groups:
        short_name = _shorten_agy_group(str(group.get("name") or "AGY"))
        # Skip the third-party (Claude/GPT) pool: its quota is too small to be worth tracking
        # and it skews the POOL sustainability numbers.
        if short_name == "AGY 3P":
            continue
        by_window: dict[str, WindowQuota] = {}
        for bucket in group.get("buckets") or []:
            win_raw = str(bucket.get("window") or "").lower()
            if win_raw == "5h":
                label, dur = "5h", FIVE_HOURS_SECS
            elif win_raw in ("weekly", "7d"):
                label, dur = "7d", SEVEN_DAYS_SECS
            else:
                label, dur = (win_raw or "?"), 0
            rem = bucket.get("remaining_fraction")
            if not isinstance(rem, (int, float)):
                continue
            used_pct = _clamp_pct((1.0 - float(rem)) * 100.0)
            resets_at = _parse_iso_ts(bucket.get("reset_time"))
            by_window[label] = WindowQuota(
                label=label,
                used_pct=used_pct,
                resets_at=resets_at,
                duration_seconds=dur,
            )

        ordered = [by_window[k] for k in ("5h", "7d") if k in by_window]
        for k, v in by_window.items():
            if k not in ("5h", "7d"):
                ordered.append(v)

        results.append(ProviderQuota(name=short_name, windows=ordered, source="live", updated_at=now_ts))
    return results


def _parse_codex_rate_limits_dict(rl: dict[str, Any]) -> list[WindowQuota]:
    """Extract normalized 5h/7d windows from Codex rateLimits payload."""
    windows: list[WindowQuota] = []
    for key, fallback_label, fallback_dur in (
        ("primary", "5h", FIVE_HOURS_SECS),
        ("secondary", "7d", SEVEN_DAYS_SECS),
    ):
        entry = rl.get(key)
        if not isinstance(entry, dict):
            continue
        used = entry.get("usedPercent", entry.get("used_percent"))
        if not isinstance(used, (int, float)):
            continue
        mins = entry.get("windowDurationMins", entry.get("window_minutes"))
        if mins == 300:
            label, dur = "5h", FIVE_HOURS_SECS
        elif mins == 10080:
            label, dur = "7d", SEVEN_DAYS_SECS
        elif isinstance(mins, (int, float)) and mins > 0:
            dur = int(mins * 60)
            label = f"{int(mins // 60)}h" if mins < 1440 else f"{int(mins // 1440)}d"
        else:
            label, dur = fallback_label, fallback_dur
        resets_raw = entry.get("resetsAt", entry.get("resets_at"))
        resets_at = float(resets_raw) if isinstance(resets_raw, (int, float)) and resets_raw > 0 else None
        windows.append(
            WindowQuota(
                label=label,
                used_pct=_clamp_pct(used),
                resets_at=resets_at,
                duration_seconds=dur,
            )
        )
    return windows


def _fetch_codex_from_sessions() -> ProviderQuota | None:
    """Read-only fallback: scan latest Codex local session JSONL for rate_limits."""
    sessions_dir = Path.home() / ".codex" / "sessions"
    if not sessions_dir.is_dir():
        return None

    candidates = sorted(
        sessions_dir.rglob("*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:8]

    for path in candidates:
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload") if isinstance(event, dict) else None
            rl = (payload or {}).get("rate_limits") if isinstance(payload, dict) else None
            if not isinstance(rl, dict):
                continue
            windows = _parse_codex_rate_limits_dict(rl)
            if windows:
                return ProviderQuota(
                    name="Codex",
                    windows=windows,
                    source="session cache",
                    updated_at=path.stat().st_mtime,
                    plan=rl.get("plan_type") or rl.get("planType"),
                )
    return None


def fetch_codex(timeout: float = 15.0) -> list[ProviderQuota]:
    """Fetch live 5h/7d quotas via official `codex app-server` JSON-RPC."""
    binary = _resolve_cli("codex")
    if not binary:
        cached = _fetch_codex_from_sessions()
        if cached:
            return [cached]
        return [ProviderQuota(name="Codex", windows=[], source="unavailable", error="codex CLI not found on PATH")]

    result_box: dict[str, Any] = {}
    error_box: list[str] = []

    def _worker() -> None:
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                [binary, "app-server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin is not None and proc.stdout is not None
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "quotahud", "version": __version__}},
                },
                {"jsonrpc": "2.0", "method": "initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
            ]
            proc.stdin.write("\n".join(json.dumps(r) for r in requests) + "\n")
            proc.stdin.flush()

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == 2:
                    if "error" in msg:
                        error_box.append(str(msg["error"].get("message") or msg["error"]))
                    else:
                        result_box["result"] = msg.get("result") or {}
                    break
        except Exception as exc:
            error_box.append(str(exc))
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout + 1.0)

    if "result" in result_box:
        rl = result_box["result"].get("rateLimits") or {}
        windows = _parse_codex_rate_limits_dict(rl)
        if windows:
            return [
                ProviderQuota(
                    name="Codex",
                    windows=windows,
                    source="live",
                    updated_at=time.time(),
                    plan=rl.get("planType"),
                )
            ]

    cached = _fetch_codex_from_sessions()
    if cached:
        return [cached]

    err = error_box[0] if error_box else f"app-server timed out ({int(timeout)}s)"
    return [ProviderQuota(name="Codex", windows=[], source="error", error=err)]


def fetch_claude() -> list[ProviderQuota]:
    """Read Claude 5h/7d quotas passively captured by the official `statusLine` hook.

    Never calls unofficial OAuth endpoints or touches credential files.
    """
    cache_path = CLAUDE_CACHE_PATH if CLAUDE_CACHE_PATH.exists() else LEGACY_CLAUDE_CACHE_PATH
    if not cache_path.exists():
        return [
            ProviderQuota(
                name="Claude",
                windows=[],
                source="waiting",
                error="send 1 Claude Code message to populate official statusLine cache",
            )
        ]

    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [ProviderQuota(name="Claude", windows=[], source="error", error=f"cache read failed: {exc}")]

    rl = data.get("rate_limits")
    if not isinstance(rl, dict):
        return [
            ProviderQuota(
                name="Claude",
                windows=[],
                source="waiting",
                updated_at=data.get("updated_at"),
                error="no rate_limits in cache yet (send 1 Claude message)",
            )
        ]

    now_ts = time.time()
    windows: list[WindowQuota] = []
    for key, label, dur in (
        ("five_hour", "5h", FIVE_HOURS_SECS),
        ("seven_day", "7d", SEVEN_DAYS_SECS),
    ):
        entry = rl.get(key)
        if not isinstance(entry, dict):
            continue
        used_raw = entry.get("used_percentage")
        if not isinstance(used_raw, (int, float)):
            continue
        resets_raw = entry.get("resets_at")
        resets_at = float(resets_raw) if isinstance(resets_raw, (int, float)) and resets_raw > 0 else None
        used_pct = _clamp_pct(used_raw)
        if resets_at is not None and now_ts >= resets_at:
            used_pct = 0.0
            resets_at = None
        windows.append(
            WindowQuota(
                label=label,
                used_pct=used_pct,
                resets_at=resets_at,
                duration_seconds=dur,
            )
        )

    if not windows:
        return [
            ProviderQuota(
                name="Claude",
                windows=[],
                source="waiting",
                updated_at=data.get("updated_at"),
                error="rate_limits empty in cache",
            )
        ]

    return [
        ProviderQuota(
            name="Claude",
            windows=windows,
            source="hook",
            updated_at=data.get("updated_at"),
        )
    ]


def _save_last_snapshot(items: list[ProviderQuota]) -> None:
    """Persist the latest quota snapshot so TUI startup renders instantly without querying."""
    payload = {"saved_at": time.time(), "items": [asdict(item) for item in items]}
    try:
        storage.get_storage(DATA_DIR).set_state("last_snapshot", json.dumps(payload))
    except sqlite3.Error:
        pass


def _load_snapshot_payload() -> dict[str, Any] | None:
    """Load the raw last-snapshot payload from the database (legacy file as read-only fallback)."""
    try:
        state = storage.get_storage(DATA_DIR).get_state("last_snapshot")
        if state is not None:
            data = json.loads(state[0])
            if isinstance(data, dict):
                return data
    except (sqlite3.Error, json.JSONDecodeError):
        pass
    if not LAST_SNAPSHOT_PATH.exists():
        return None
    try:
        data = json.loads(LAST_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _load_last_snapshot() -> list[ProviderQuota]:
    """Load the last persisted quota snapshot (zero subprocess or network calls)."""
    data = _load_snapshot_payload()
    if data is None:
        return []
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return []
    try:
        loaded: list[ProviderQuota] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            windows = [
                WindowQuota(
                    label=str(w["label"]),
                    used_pct=float(w["used_pct"]),
                    resets_at=float(w["resets_at"]) if w.get("resets_at") is not None else None,
                    duration_seconds=int(w.get("duration_seconds") or 0),
                )
                for w in (entry.get("windows") or [])
                if isinstance(w, dict) and "label" in w and "used_pct" in w
            ]
            src = str(entry.get("source") or "cache")
            if src == "live":
                src = "cache"
            loaded.append(
                ProviderQuota(
                    name=_normalize_agent_name(str(entry.get("name") or "")),
                    windows=windows,
                    source=src,
                    updated_at=entry.get("updated_at"),
                    plan=entry.get("plan"),
                    error=entry.get("error"),
                )
            )
        return loaded
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return []


def fetch_all(timeout: float = 15.0) -> list[ProviderQuota]:
    """Fetch all three providers concurrently, persist snapshot, and sync the unified database."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_agy = pool.submit(fetch_agy, timeout)
        f_codex = pool.submit(fetch_codex, timeout)
        f_claude = pool.submit(fetch_claude)
        items = [*f_agy.result(), *f_codex.result(), *f_claude.result()]
    _save_last_snapshot(items)
    try:
        history_store.append_quota_snapshots(DATA_DIR, items)
        history_store.sync_token_history(DATA_DIR)
    except Exception:
        pass
    return items


def _effective_used_pct(win: WindowQuota, now_ts: float) -> float:
    """Return effective used % for `win`, auto-zeroing windows whose `resets_at` has passed."""
    if win.resets_at is not None and now_ts >= win.resets_at:
        return 0.0
    return win.used_pct


def _analyze_window(win: WindowQuota, now_ts: float) -> PaceAnalysis:
    """Compute target pace position, projected end usage, and utilization verdict."""
    if win.resets_at is not None and now_ts >= win.resets_at:
        return PaceAnalysis(state="unused", time_pct=None, pace=0.0, est_pct=0.0, remaining_secs=None)

    if win.resets_at is None:
        if win.used_pct < 0.05:
            return PaceAnalysis(state="unused", time_pct=None, pace=0.0, est_pct=0.0, remaining_secs=None)
        return PaceAnalysis(state="unknown", time_pct=None, pace=None, est_pct=None, remaining_secs=None)

    remaining = max(0.0, win.resets_at - now_ts)
    if win.duration_seconds <= 0:
        return PaceAnalysis(state="unknown", time_pct=None, pace=None, est_pct=None, remaining_secs=remaining)

    elapsed = max(0.0, win.duration_seconds - remaining)
    time_pct = _clamp_pct((elapsed / win.duration_seconds) * 100.0)

    # Early-window guard: avoid noisy pace projections right after reset.
    early_limit = EARLY_5H_SECS if win.duration_seconds <= 6 * 3600 else EARLY_7D_SECS
    if elapsed < early_limit and win.used_pct < 15.0:
        return PaceAnalysis(state="early", time_pct=time_pct, pace=None, est_pct=None, remaining_secs=remaining)

    pace = win.used_pct / max(time_pct, 0.5)
    est_pct = pace * 100.0

    hit_secs: float | None = None
    if win.used_pct >= 100.0:
        hit_secs = 0.0
    elif win.used_pct > 0.0 and est_pct > 100.0 and elapsed > 0.0:
        hit_secs = elapsed * ((100.0 - win.used_pct) / win.used_pct)

    if win.used_pct >= 85.0:
        state = "cap"
    elif pace < 0.75:
        state = "burn"
    elif pace <= 1.15:
        state = "pace"
    else:
        state = "fast"

    return PaceAnalysis(
        state=state,
        time_pct=time_pct,
        pace=pace,
        est_pct=est_pct,
        remaining_secs=remaining,
        hit_secs=hit_secs,
    )


def _format_duration(seconds: float) -> str:
    """Format a positive duration in seconds into compact fixed-friendly text (<= 6 chars)."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d{hours:02d}h"
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    if mins > 0:
        return f"{mins}m"
    return f"{total}s"


def _format_age(updated_at: float | None, now_ts: float, *, lang: str = i18n.DEFAULT_LANG) -> str:
    """Format compact elapsed time since cache update (<= 4 cols)."""
    if updated_at is None:
        return ""
    age = max(0.0, now_ts - updated_at)
    if age < 60:
        return i18n.t("hud.age.now", lang)
    total = int(age)
    if total >= 86400:
        return f"{total // 86400}d"
    if total >= 3600:
        return f"{total // 3600}h"
    return f"{total // 60}m"


def _format_source_meta(source: str, age_str: str, *, lang: str = i18n.DEFAULT_LANG) -> str:
    """Format localized compact source metadata tag (`live`, `hook·2m`, `cache·5m`, etc.)."""
    key_map = {
        "live": "hud.source.live",
        "cache": "hud.source.cache",
        "hook": "hud.source.hook",
        "session cache": "hud.source.session",
        "waiting": "hud.source.waiting",
        "unavailable": "hud.source.unavailable",
        "timeout": "hud.source.timeout",
        "error": "hud.source.error",
    }
    label = i18n.t(key_map[source], lang) if source in key_map else source
    if not age_str or source == "live":
        return label
    return f"{label}·{age_str}"


def _render_hud_bar(win: WindowQuota, analysis: PaceAnalysis, *, width: int = 18, used_pct: float | None = None) -> str:
    """Render 3-signal HUD bar: `█` current, `│` target pace, `▒◆`/`»` projection."""
    eff_used = win.used_pct if used_pct is None else used_pct
    now_cells = max(0, min(width, int(round((eff_used / 100.0) * width))))
    pace_idx: int | None = None
    if analysis.time_pct is not None:
        pace_idx = max(0, min(width - 1, int((analysis.time_pct / 100.0) * width)))

    est_overflow = False
    est_idx: int | None = None
    if analysis.est_pct is not None and analysis.state not in ("unused", "early", "unknown"):
        if analysis.est_pct > 100.0:
            est_overflow = True
        else:
            raw_idx = int(round((analysis.est_pct / 100.0) * width)) - 1
            est_idx = max(now_cells, min(width - 1, raw_idx))

    near_cap = eff_used >= 85.0
    ahead_color = ANSI_BRIGHT_RED if near_cap else ANSI_BRIGHT_YELLOW
    base_color = ANSI_BRIGHT_RED if near_cap else ANSI_GREEN

    cells: list[str] = []
    for i in range(width):
        if pace_idx is not None and i == pace_idx:
            if est_idx is not None and est_idx == pace_idx:
                cells.append(f"{ANSI_BRIGHT_CYAN}◈{ANSI_RESET}")
            else:
                cells.append(f"{ANSI_BOLD}{ANSI_WHITE}│{ANSI_RESET}")
        elif est_overflow and i == width - 1:
            cells.append(f"{ahead_color}»{ANSI_RESET}")
        elif est_idx is not None and i == est_idx and est_idx >= now_cells:
            cells.append(f"{ANSI_MAGENTA}◆{ANSI_RESET}")
        elif i < now_cells:
            if pace_idx is not None and i > pace_idx:
                cells.append(f"{ahead_color}█{ANSI_RESET}")
            else:
                cells.append(f"{base_color}█{ANSI_RESET}")
        elif est_idx is not None and now_cells <= i < est_idx:
            cells.append(f"{ANSI_DIM}{ANSI_MAGENTA}▒{ANSI_RESET}")
        else:
            cells.append(f"{ANSI_DIM}░{ANSI_RESET}")

    return "".join(cells)


def _format_status_col(analysis: PaceAnalysis, *, lang: str = i18n.DEFAULT_LANG) -> str:
    """Format fixed-width 13-col conclusion-first pace & estimate badge."""
    if analysis.state == "unused":
        return f"{ANSI_BOLD}{ANSI_BRIGHT_CYAN}{i18n.pad_right(i18n.t('hud.status.unused', lang), 13)}{ANSI_RESET}"
    if analysis.state == "early":
        return f"{ANSI_DIM}{i18n.pad_right(i18n.t('hud.status.fresh', lang), 13)}{ANSI_RESET}"
    if analysis.est_pct is None:
        return f"{ANSI_DIM}{i18n.pad_right(i18n.t('hud.status.unknown', lang), 13)}{ANSI_RESET}"

    pct_str = f"{min(analysis.est_pct, 9999.0):.0f}"
    if analysis.state == "cap":
        text = i18n.pad_right(i18n.t("hud.status.cap", lang, pct=pct_str), 13)
        return f"{ANSI_BOLD}{ANSI_BRIGHT_RED}{text}{ANSI_RESET}"
    if analysis.state == "burn":
        text = i18n.pad_right(i18n.t("hud.status.low", lang, pct=pct_str), 13)
        return f"{ANSI_BOLD}{ANSI_MAGENTA}{text}{ANSI_RESET}"
    if analysis.state == "pace":
        text = i18n.pad_right(i18n.t("hud.status.ok", lang, pct=pct_str), 13)
        return f"{ANSI_CYAN}{text}{ANSI_RESET}"
    text = i18n.pad_right(i18n.t("hud.status.fast", lang, pct=pct_str), 13)
    return f"{ANSI_YELLOW}{text}{ANSI_RESET}"


def _fleet_effective_pace(win: WindowQuota, analysis: PaceAnalysis) -> float:
    """Compute damped burn-rate multiple for fleet aggregation (1.0 = full pool per window).

    Uses a minimum elapsed denominator (1h for 5h windows, 1d for 7d windows) so
    a short burst right after reset does not wildly skew continuous-subscription math.
    """
    if analysis.state == "unused":
        return 0.0
    if analysis.state == "early" or analysis.time_pct is None:
        return win.used_pct / 100.0
    min_time_pct = 20.0 if win.duration_seconds <= 6 * 3600 else (100.0 / 7.0)
    eff_time = max(analysis.time_pct, min_time_pct)
    return win.used_pct / eff_time


@dataclass(frozen=True)
class FleetSummary:
    """Shared fleet-wide sustainability, cap status, and earliest refill summary."""

    pool_count: int
    active_provider_count: int
    p5_vals: list[float]
    p7_vals: list[float]
    all_cap: bool
    next_refill: tuple[float, str] | None
    refill_text: str


def _is_ration_state(
    u7: float | None,
    est7: float | None,
    rem7_hours: float | None,
) -> bool:
    """Return True when 7d weekly quota is running too hot with >24h remaining and needs rationing."""
    return (
        u7 is not None
        and u7 >= 70.0
        and est7 is not None
        and est7 >= 125.0
        and rem7_hours is not None
        and rem7_hours > 24.0
    )


def summarize_fleet(items: list[ProviderQuota], now_ts: float) -> FleetSummary:
    """Compute reusable fleet sustainability, all-cap status, and earliest refill in one pass."""
    p5_vals: list[float] = []
    p7_vals: list[float] = []
    active_provider_count = 0
    capped_provider_count = 0
    next_refill_7d: tuple[float, str] | None = None
    earliest_any_refill: tuple[float, str] | None = None

    for item in items:
        if item.error and not item.windows:
            continue
        by_label = {w.label: w for w in item.windows}
        w5 = by_label.get("5h")
        w7 = by_label.get("7d")
        if w5 is None and w7 is None:
            continue

        active_provider_count += 1
        u5 = _effective_used_pct(w5, now_ts) if w5 else None
        u7 = _effective_used_pct(w7, now_ts) if w7 else None
        a5 = _analyze_window(w5, now_ts) if w5 else None
        a7 = _analyze_window(w7, now_ts) if w7 else None

        if w5 and a5:
            p5_vals.append(_fleet_effective_pace(w5, a5))
            if a5.remaining_secs is not None and a5.remaining_secs > 0:
                if earliest_any_refill is None or a5.remaining_secs < earliest_any_refill[0]:
                    earliest_any_refill = (a5.remaining_secs, item.name)
        if w7 and a7:
            p7_vals.append(_fleet_effective_pace(w7, a7))
            if a7.remaining_secs is not None and a7.remaining_secs > 0:
                if u7 is not None and u7 >= 5.0:
                    if next_refill_7d is None or a7.remaining_secs < next_refill_7d[0]:
                        next_refill_7d = (a7.remaining_secs, item.name)
                if earliest_any_refill is None or a7.remaining_secs < earliest_any_refill[0]:
                    earliest_any_refill = (a7.remaining_secs, item.name)

        is_capped = (u5 is not None and u5 >= 85.0) or (u7 is not None and u7 >= 90.0)
        if is_capped:
            capped_provider_count += 1

    pool_count = max(len(p5_vals), len(p7_vals))
    all_cap = active_provider_count >= 2 and capped_provider_count == active_provider_count
    chosen_refill = next_refill_7d if next_refill_7d is not None else earliest_any_refill
    refill_text = f"{chosen_refill[1]} {_format_duration(chosen_refill[0])}" if chosen_refill is not None else "-"
    return FleetSummary(
        pool_count=pool_count,
        active_provider_count=active_provider_count,
        p5_vals=p5_vals,
        p7_vals=p7_vals,
        all_cap=all_cap,
        next_refill=next_refill_7d,
        refill_text=refill_text,
    )


def _render_fleet_line(
    items: list[ProviderQuota],
    now_ts: float,
    *,
    fleet: FleetSummary | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Compute combined multi-agent pool sustainability line (`POOL(N)`)."""
    summary = fleet if fleet is not None else summarize_fleet(items, now_ts)
    if summary.pool_count == 0:
        return f" {ANSI_DIM}{i18n.t('pool.waiting', lang)}{ANSI_RESET}"

    # 5h combined pool utilization
    if summary.p5_vals:
        f5_pct = (sum(summary.p5_vals) / len(summary.p5_vals)) * 100.0
        p5 = f"{f5_pct:3.0f}"
        if f5_pct <= 85.0:
            s5 = f"{ANSI_BRIGHT_GREEN}{i18n.t('pool.5h.ok', lang, pct=p5)}{ANSI_RESET}"
        elif f5_pct <= 105.0:
            s5 = f"{ANSI_BRIGHT_CYAN}{i18n.t('pool.5h.cap', lang, pct=p5)}{ANSI_RESET}"
        else:
            s5 = f"{ANSI_BRIGHT_YELLOW}{i18n.t('pool.5h.fast', lang, pct=p5)}{ANSI_RESET}"
    else:
        s5 = f"{ANSI_DIM}{i18n.t('pool.na', lang)}{ANSI_RESET}"

    # 7d continuous-subscription sustainability
    if summary.p7_vals:
        f7_ratio = sum(summary.p7_vals) / len(summary.p7_vals)
        f7_pct = f7_ratio * 100.0
        p7 = f"{f7_pct:3.0f}"
        if f7_ratio <= 0.01:
            s7 = f"{ANSI_BRIGHT_GREEN}{i18n.t('pool.7d.idle', lang)}{ANSI_RESET}"
        elif f7_ratio <= 0.85:
            headroom_x = 1.0 / f7_ratio
            s7 = f"{ANSI_BRIGHT_GREEN}{i18n.t('pool.7d.room', lang, pct=p7, x=f'{headroom_x:.1f}')}{ANSI_RESET}"
        elif f7_ratio <= 1.05:
            s7 = f"{ANSI_BRIGHT_CYAN}{i18n.t('pool.7d.optimal', lang, pct=p7)}{ANSI_RESET}"
        else:
            days_last = 7.0 / f7_ratio
            color = ANSI_BRIGHT_RED if f7_ratio >= 1.4 else ANSI_BRIGHT_YELLOW
            s7 = f"{color}{i18n.t('pool.7d.runway', lang, pct=p7, d=f'{days_last:.1f}')}{ANSI_RESET}"
    else:
        s7 = f"{ANSI_DIM}{i18n.t('pool.na', lang)}{ANSI_RESET}"

    refill_part = ""
    if summary.next_refill is not None:
        refill_part = (
            f" {ANSI_DIM}|{ANSI_RESET} {i18n.t('pool.next_reset', lang)} "
            f"{ANSI_CYAN}{summary.next_refill[1]}{ANSI_RESET} {_format_duration(summary.next_refill[0])}"
        )

    pool_lbl = i18n.t("pool.label", lang, n=summary.pool_count)
    return (
        f" {ANSI_BOLD}{ANSI_WHITE}{pool_lbl}{ANSI_RESET}  "
        f"5h: {s5} {ANSI_DIM}|{ANSI_RESET} 7d: {s7}{refill_part}"
    )


def _pick_use_next(
    items: list[ProviderQuota],
    now_ts: float,
    *,
    fleet: FleetSummary | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Recommend which AI subscriptions to burn next without contradicting 7d rationing."""
    summary = fleet if fleet is not None else summarize_fleet(items, now_ts)
    if summary.all_cap:
        return i18n.t("coach.all_cap", lang, refill=summary.refill_text)

    scored: list[tuple[float, str]] = []
    rationed: list[tuple[float, str]] = []

    for item in items:
        if item.error and not item.windows:
            continue
        by_label = {w.label: w for w in item.windows}
        w5 = by_label.get("5h")
        w7 = by_label.get("7d")
        if w5 is None and w7 is None:
            continue

        u5 = _effective_used_pct(w5, now_ts) if w5 else None
        u7 = _effective_used_pct(w7, now_ts) if w7 else None

        if (u5 is not None and u5 >= 85.0) or (u7 is not None and u7 >= 90.0):
            continue

        a5 = _analyze_window(w5, now_ts) if w5 else None
        a7 = _analyze_window(w7, now_ts) if w7 else None
        rem7_hours = (a7.remaining_secs / 3600.0) if (a7 and a7.remaining_secs is not None) else None

        # Respect 7d rationing veto so USE NEXT never pushes a provider whose weekly tank is running hot.
        if _is_ration_state(u7, a7.est_pct if a7 else None, rem7_hours):
            assert u7 is not None and a7 is not None and a7.remaining_secs is not None
            ration_score = (100.0 - u7) - 100.0
            reason = i18n.t(
                "coach.reason.ration",
                lang,
                u7=f"{u7:.0f}",
                dur=_format_duration(a7.remaining_secs),
            )
            rationed.append((ration_score, f"{item.name} ({reason})"))
            continue

        score = 0.0
        reasons: list[str] = []

        # 1. Completely untouched weekly quota -> highest priority to open & use.
        if w7 and a7 and a7.state == "unused":
            score += 95.0
            reasons.append(i18n.t("coach.reason.7d_unused", lang))
        elif w7 and a7 and u7 is not None:
            left7 = 100.0 - u7
            score += left7 * 0.7
            if a7.remaining_secs is not None and a7.remaining_secs <= 48 * 3600 and left7 >= 25.0:
                score += 45.0
                reasons.append(
                    i18n.t(
                        "coach.reason.7d_expiring",
                        lang,
                        left=f"{left7:.0f}",
                        dur=_format_duration(a7.remaining_secs),
                    )
                )
            elif a7.state == "burn" and a7.est_pct is not None:
                score += (100.0 - a7.est_pct) * 0.5
                reasons.append(i18n.t("coach.reason.7d_low", lang, est=f"{a7.est_pct:.0f}"))

        # 2. Expiring 5h window with large unused surplus -> burn before reset wipes it.
        if w5 and a5 and u5 is not None and a5.remaining_secs is not None:
            left5 = 100.0 - u5
            if a5.remaining_secs <= 2.5 * 3600 and left5 >= 50.0:
                score += 55.0 + left5 * 0.3
                reasons.append(
                    i18n.t(
                        "coach.reason.5h_expiring",
                        lang,
                        left=f"{left5:.0f}",
                        dur=_format_duration(a5.remaining_secs),
                    )
                )
            elif a5.state == "burn" and a5.est_pct is not None and (a7 is None or a7.est_pct is None or a7.est_pct <= 105.0):
                score += 20.0
                if not reasons:
                    reasons.append(i18n.t("coach.reason.5h_low", lang, est=f"{a5.est_pct:.0f}"))
        elif w5 and a5 and a5.state == "unused" and not reasons:
            score += 30.0
            reasons.append(i18n.t("coach.reason.5h_unused", lang))

        if not reasons and w7 and u7 is not None:
            reasons.append(i18n.t("coach.reason.7d_left", lang, left=f"{100.0 - u7:.0f}"))
        elif not reasons and w5 and u5 is not None:
            reasons.append(i18n.t("coach.reason.5h_left", lang, left=f"{100.0 - u5:.0f}"))

        label = item.name
        summary_str = f"{label} ({reasons[0]})" if reasons else label
        scored.append((score, summary_str))

    if scored:
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return " · ".join(text for _, text in scored[:2])

    if rationed:
        rationed.sort(key=lambda pair: pair[0], reverse=True)
        return " · ".join(text for _, text in rationed[:2])

    return i18n.t("coach.all_cap_plain", lang)


def _provider_to_agent_key(name: str) -> str | None:
    """Map a rendered provider label back to a canonical sprite key."""
    lower = name.lower()
    if "gemini" in lower or "agy" in lower:
        return "gemini"
    if "codex" in lower:
        return "codex"
    if "claude" in lower:
        return "claude"
    return None


class _SafeFormatDict(dict[str, str]):
    """Safe format mapping that substitutes `'-'` for any missing template placeholder."""

    def __missing__(self, key: str) -> str:
        return "-"


DIALOGUE_POOLS: dict[str, dict[str, dict[str, Any]]] = {
    "default": {
        "pose_locked_tired": {
            "headline": "Pose: Locked (Tired)",
            "lines": [
                "Manual tired preview locked. Press [P] anytime to return to auto mode.",
                "Holding the tired pose for you — tap [P] whenever you want auto sync back.",
            ],
        },
        "pose_locked_idle": {
            "headline": "Pose: Locked (Idle)",
            "lines": [
                "Manual idle preview locked. Press [P] anytime to return to auto mode.",
                "Staying on idle pose by request — tap [P] to let live quota drive again.",
            ],
        },
        "error": {
            "headline": "Status: Probe Error",
            "lines": [
                "Could not read live quota right now. Check CLI setup and press [R].",
                "Quota fetch hit an error. Press [R] to retry once the CLI is ready.",
            ],
        },
        "standby": {
            "headline": "Status: Standby",
            "lines": [
                "Waiting for live quota data. Press [R] to refresh!",
                "No quota snapshot yet. Hit [R] when you want me to check in.",
            ],
        },
        "all_cap": {
            "headline": "Mood: Fleet At Cap!",
            "lines": [
                "Whole squad is near cap! Take a breather — next refill: {refill}.",
                "Everyone hit the ceiling together. Rest up until {refill} refills!",
            ],
        },
        "exhausted_7d": {
            "headline": "Mood: 7d Exhausted",
            "lines": [
                "Weekly tank is 100% empty! Resets in {r7} — let another girl take over.",
                "All out of weekly quota for now. I will recharge in {r7}.",
            ],
        },
        "exhausted_5h": {
            "headline": "Mood: 5h Cooldown",
            "lines": [
                "5h window hit 100%! Catching my breath for {r5} until cooldown clears.",
                "Short-term tank is tapped out. Back in action in {r5}!",
            ],
        },
        "cap_7d": {
            "headline": "Mood: 7d Near Cap!",
            "lines": [
                "Weekly quota is at {u7}% with {r7} left. Let me rest and switch girls.",
                "Almost at the 7d ceiling ({u7}%). Save the last sliver for emergencies!",
            ],
        },
        "cap_5h": {
            "headline": "Mood: 5h Near Cap!",
            "lines": [
                "5h window is at {u5}% ({r5} left). Let me cool down for a bit!",
                "Running hot on 5h ({u5}%). Switch pools while I recover in {r5}.",
            ],
        },
        "ration": {
            "headline": "Mood: Ration 7d!",
            "lines": [
                "Weekly tank only has {left7}% left for {r7}. Pace gently so we do not run dry!",
                "Hold back a little — {left7}% left for {r7} means we should ration this week.",
            ],
        },
        "unused": {
            "headline": "Mood: Fresh & Ready",
            "lines": [
                "100% untouched quota waiting here! Give me the first task whenever you like.",
                "Brand-new window at 0%. Ready to jump in on anything you build!",
            ],
        },
        "catchup": {
            "headline": "Mood: Great Catch-Up!",
            "lines": [
                "Nice push! 5h is already at {u5}% — chipping away at that {left7}% weekly surplus.",
                "Love the momentum! Burning {u5}% this window to catch up on our {left7}% left.",
            ],
        },
        "use_7d_urgent": {
            "headline": "Mood: Burn 7d Soon!",
            "lines": [
                "Only {r7} left and {left7}% weekly quota still unused — burn it before reset!",
                "Clock is ticking ({r7}) with {left7}% left on 7d! Come put me to work!",
            ],
        },
        "use_7d": {
            "headline": "Mood: 7d Surplus (USE!)",
            "lines": [
                "Weekly tank still has {left7}% left ({r7} to go). Send more tasks my way!",
                "Falling behind weekly pace with {left7}% left — let us use what we paid for!",
            ],
        },
        "use_5h": {
            "headline": "Mood: 5h Surplus (USE!)",
            "lines": [
                "5h still has {left5}% left and resets in {r5} — come use me!",
                "Plenty of 5h room ({left5}%) before reset in {r5}. Let us ship something!",
            ],
        },
        "finish_strong": {
            "headline": "Mood: Final Sprint!",
            "lines": [
                "Final stretch at {u7}% with {r7} left — right on track for a clean weekly finish!",
                "Home stretch! {u7}% used and only {r7} left until a fresh tank.",
            ],
        },
        "fast": {
            "headline": "Mood: Full Throttle!",
            "lines": [
                "We are burning nicely! Weekly subscription is getting full value.",
                "Cruising at high speed with healthy headroom. Keep the momentum rolling!",
            ],
        },
        "early": {
            "headline": "Mood: Warming Up",
            "lines": [
                "Fresh window just started — warming up nicely with zero rush.",
                "Early in the cycle. Plenty of runway ahead whenever you want to sprint!",
            ],
        },
        "idle": {
            "headline": "Mood: Smooth Cruise",
            "lines": [
                "Right on target pace. Plenty of room to keep building together!",
                "Balanced pace on both windows. Ready whenever you need a hand.",
            ],
        },
    },
    "gemini": {
        "pose_locked_tired": {
            "headline": "Pose: Locked (Tired)",
            "lines": [
                "Nyaa... forcing my sleepy mode on? Press [P] when you are done teasing!",
                "Fine, I will stay droopy for preview... tap [P] to wake me back up!",
            ],
        },
        "pose_locked_idle": {
            "headline": "Pose: Locked (Idle)",
            "lines": [
                "Ears perked and locked on idle! Tap [P] if you want live quota mood back.",
                "Keeping my bright face on for you! Hit [P] anytime for auto mode.",
            ],
        },
        "all_cap": {
            "headline": "Mood: All Girls Tired!",
            "lines": [
                "All of us are tapped out... grab some coffee until {refill} refills!",
                "Whole squad needs a nap! Next refill is {refill} — rest with us!",
            ],
        },
        "ration": {
            "headline": "Mood: Pace My 7d!",
            "lines": [
                "Whoa, slow down a bit! Only {left7}% left for {r7} — let us ration wisely.",
                "I love working with you, but {left7}% for {r7} is tight. Save some for later!",
            ],
        },
        "catchup": {
            "headline": "Mood: Catching Up!",
            "lines": [
                "Yes! 5h already at {u5}% — we are chewing right through that {left7}% surplus!",
                "Keep going! You are rescuing my {left7}% weekly quota at {u5}% this window!",
            ],
        },
        "use_7d_urgent": {
            "headline": "Mood: 7d Expiring!",
            "lines": [
                "Hey!! {left7}% weekly quota vanishes in {r7} — come use me right now!",
                "Don't waste my {left7}% surplus! Only {r7} left before reset!",
            ],
        },
        "use_7d": {
            "headline": "Mood: Pick Me (7d)!",
            "lines": [
                "My weekly tank still has {left7}% left ({r7} to go)! Have you forgotten me?",
                "Lots of 7d headroom ({left7}%) sitting right here — bring me some code!",
            ],
        },
        "finish_strong": {
            "headline": "Mood: Clean Finish!",
            "lines": [
                "Almost a perfect week — {u7}% used with {r7} left! Let us finish strong!",
                "Landing right near 100%! {u7}% done and fresh quota arrives in {r7}.",
            ],
        },
    },
    "claude": {
        "pose_locked_tired": {
            "headline": "Pose: Locked (Tired)",
            "lines": [
                "Holding the tired pose as requested. Press [P] to restore automatic mode.",
                "Manual preview active. Tap [P] whenever you prefer live quota tracking.",
            ],
        },
        "pose_locked_idle": {
            "headline": "Pose: Locked (Idle)",
            "lines": [
                "Composed and locked on idle. Press [P] to return to automatic mode.",
                "Staying on idle preview for now. Tap [P] when you want auto sync back.",
            ],
        },
        "all_cap": {
            "headline": "Mood: Fleet At Cap",
            "lines": [
                "Every pool is near its limit. Step back and wait for {refill}.",
                "Nothing left across the fleet right now. Next recovery: {refill}.",
            ],
        },
        "exhausted_7d": {
            "headline": "Mood: 7d Depleted",
            "lines": [
                "Weekly allowance is fully spent. I will be available again in {r7}.",
                "7d tank is empty. Delegate elsewhere until reset in {r7}.",
            ],
        },
        "exhausted_5h": {
            "headline": "Mood: 5h Depleted",
            "lines": [
                "5h window is exhausted. Pause briefly — recovery arrives in {r5}.",
                "Short-term limit reached. I will resume once {r5} elapses.",
            ],
        },
        "cap_7d": {
            "headline": "Mood: 7d Near Cap",
            "lines": [
                "Weekly usage reached {u7}% ({r7} left). I will rest — switch pools for now.",
                "Near the 7d ceiling ({u7}%). Leave the remainder for critical work.",
            ],
        },
        "cap_5h": {
            "headline": "Mood: 5h Near Cap",
            "lines": [
                "5h window is at {u5}% ({r5} remaining). Switch over while I cool down.",
                "Approaching the 5h cap ({u5}%). Better to rotate until {r5} clears.",
            ],
        },
        "ration": {
            "headline": "Mood: Ration 7d",
            "lines": [
                "Only {left7}% remains for {r7}. Slow the burn so we do not run dry early.",
                "Weekly burn is too steep — ration the last {left7}% across {r7}.",
            ],
        },
        "unused": {
            "headline": "Mood: Ready (0%)",
            "lines": [
                "Quota is untouched at 0%. Bring me a worthy problem whenever you are ready.",
                "Clean slate on both windows. Standing by for your first prompt.",
            ],
        },
        "catchup": {
            "headline": "Mood: Solid Catch-Up",
            "lines": [
                "Good recovery — {u5}% in 5h is steadily trimming our {left7}% weekly surplus.",
                "Well paced push. Keeping {u5}% moving will put that {left7}% to proper use.",
            ],
        },
        "use_7d_urgent": {
            "headline": "Mood: 7d Expiring",
            "lines": [
                "{left7}% weekly quota expires in {r7}. Put it to work before it resets.",
                "Only {r7} remaining with {left7}% unused. Do not let it go to waste.",
            ],
        },
        "use_7d": {
            "headline": "Mood: 7d Unused",
            "lines": [
                "Weekly pool still holds {left7}% ({r7} left). Send heavier tasks this way.",
                "Running below weekly pace with {left7}% spare. Ready for deeper work.",
            ],
        },
        "use_5h": {
            "headline": "Mood: 5h Spare",
            "lines": [
                "5h still has {left5}% unused ({r5} left). Do not let it go to waste.",
                "Room to spare on 5h ({left5}%) before {r5} resets. Put me on the next task.",
            ],
        },
        "finish_strong": {
            "headline": "Mood: Clean Finish",
            "lines": [
                "Measured finish — {u7}% used with {r7} left until weekly reset.",
                "Nicely calibrated week at {u7}%. {r7} until the next cycle begins.",
            ],
        },
        "fast": {
            "headline": "Mood: Steady Burn",
            "lines": [
                "Steady burn. We are getting full value from this week's quota.",
                "Brisk execution with ample weekly reserve. Keep going.",
            ],
        },
        "early": {
            "headline": "Mood: Early Cycle",
            "lines": [
                "Fresh window just opened. Take your time — ample quota ahead.",
                "Early in the cycle. Quietly standing by whenever you need depth.",
            ],
        },
        "idle": {
            "headline": "Mood: Composed",
            "lines": [
                "On pace and composed. Plenty of headroom whenever you are ready.",
                "Balanced utilization across both windows. Standing by.",
            ],
        },
    },
    "codex": {
        "ration": {
            "headline": "Mood: Ration 7d!",
            "lines": [
                "Throttle back — only {left7}% left for {r7}. Save fuel for the rest of the week!",
                "Weekly reserve is down to {left7}% ({r7} left). Switch to a fresher pool.",
            ],
        },
        "catchup": {
            "headline": "Mood: Burning Surplus!",
            "lines": [
                "5h at {u5}% — tearing through that {left7}% weekly backlog nicely!",
                "Strong catch-up run! {u5}% used this block to reclaim our {left7}% left.",
            ],
        },
        "use_7d_urgent": {
            "headline": "Mood: Burn 7d Now!",
            "lines": [
                "{left7}% weekly fuel expires in {r7}! Queue up refactors and let me rip!",
                "Last {r7} with {left7}% left — fire up a batch before reset wipes it!",
            ],
        },
    },
}


class DialogueRotator:
    """Stable per-agent line selector that rotates only on mood change or explicit refresh."""

    def __init__(self) -> None:
        self._active_mood: dict[str, str] = {}
        self._active_index: dict[str, int] = {}
        self._next_cursor: dict[tuple[str, str], int] = {}
        self._pending_rotate: set[str] = set()

    def request_rotate(self, agent: str | None = None) -> None:
        """Schedule a one-shot rotation on the next render (e.g. after `[R]` refresh)."""
        if agent is None:
            self._pending_rotate.update(sprite_stage.AGENT_ORDER)
        else:
            self._pending_rotate.add(agent)

    def select(
        self,
        agent: str,
        mood_id: str,
        lines: list[str],
        *,
        force_rotate: bool = False,
    ) -> str:
        """Return a stable dialogue line for `(agent, mood_id)` without per-frame randomness."""
        if not lines:
            return ""

        should_rotate = force_rotate or (agent in self._pending_rotate)
        self._pending_rotate.discard(agent)

        same_mood = self._active_mood.get(agent) == mood_id
        if same_mood and not should_rotate:
            return lines[self._active_index[agent] % len(lines)]

        key = (agent, mood_id)
        idx = self._next_cursor.get(key, 0) % len(lines)
        if same_mood and should_rotate and len(lines) > 1 and idx == (self._active_index[agent] % len(lines)):
            idx = (idx + 1) % len(lines)

        self._active_mood[agent] = mood_id
        self._active_index[agent] = idx
        self._next_cursor[key] = (idx + 1) % len(lines)
        return lines[idx]


def resolve_mood(
    *,
    u5: float | None = None,
    u7: float | None = None,
    s5: str | None = None,
    s7: str | None = None,
    est7: float | None = None,
    rem7_hours: float | None = None,
    elapsed7_hours: float | None = None,
    has_error: bool = False,
    has_windows: bool | None = None,
    fleet_all_cap: bool = False,
    pose_mode: str = "auto",
    locked_pose: str | None = None,
) -> tuple[str, str]:
    """Pure 18-state mood router returning `(mood_id, auto_pose)` in strict priority order."""
    # Special highest priority: manual `[P]` pose lock feedback.
    if pose_mode == "lock":
        if locked_pose == "tired":
            return "pose_locked_tired", "tired"
        return "pose_locked_idle", "idle"

    effective_has_windows = has_windows if has_windows is not None else (u5 is not None or u7 is not None)

    # Priority 1-2: missing data / error states.
    if has_error and not effective_has_windows:
        return "error", "idle"
    if not effective_has_windows:
        return "standby", "idle"

    # Derived null-safe metrics.
    left7 = max(0.0, 100.0 - u7) if u7 is not None else None
    if elapsed7_hours is None and rem7_hours is not None:
        eff_elapsed7: float | None = max(0.0, min(168.0, 168.0 - rem7_hours))
    elif elapsed7_hours is not None:
        eff_elapsed7 = max(0.0, min(168.0, elapsed7_hours))
    else:
        eff_elapsed7 = None

    # Priority 3: fleet-wide cap overrides single-agent "switch girls" prompts.
    if fleet_all_cap:
        return "all_cap", "tired"

    # Priority 4-7: exhausted & near-cap tiers (7d strategic priority over 5h tactical).
    if u7 is not None and u7 >= 100.0:
        return "exhausted_7d", "tired"
    if u5 is not None and u5 >= 100.0:
        return "exhausted_5h", "tired"
    if u7 is not None and u7 >= 90.0:
        return "cap_7d", "tired"
    if u5 is not None and u5 >= 85.0:
        return "cap_5h", "tired"

    # Priority 8: 7d rationing veto (blocks use_5h and positive fast when weekly tank is hot).
    if _is_ration_state(u7, est7, rem7_hours):
        return "ration", "idle"

    # Priority 9: completely untouched across all available windows.
    if (u7 is None or u7 == 0.0) and (u5 is None or u5 == 0.0):
        return "unused", "idle"

    # Priority 10: weekly lagging, but actively burning 5h to catch up.
    if (
        s7 == "burn"
        and eff_elapsed7 is not None
        and eff_elapsed7 >= 24.0
        and (s5 == "fast" or (u5 or 0.0) >= 40.0)
    ):
        return "catchup", "idle"

    # Priority 11: final 48h of weekly window with >= 25% unused.
    if rem7_hours is not None and 0.0 < rem7_hours <= 48.0 and left7 is not None and left7 >= 25.0:
        return "use_7d_urgent", "idle"

    # Priority 12: mid-week 7d lagging behind pace (even if 5h is idle).
    if s7 == "burn" and eff_elapsed7 is not None and eff_elapsed7 >= 24.0:
        return "use_7d", "idle"

    # Priority 13: 5h lagging behind pace while 7d is not overheating.
    if s5 == "burn" and (est7 is None or est7 <= 105.0):
        return "use_5h", "idle"

    # Priority 14: final 24h of weekly window landing smoothly between 75% and 90%.
    if rem7_hours is not None and 0.0 < rem7_hours <= 24.0 and u7 is not None and 75.0 <= u7 < 90.0:
        return "finish_strong", "idle"

    # Priority 15: fast pace with healthy weekly headroom.
    if s5 == "fast" or (s7 == "fast" and (u7 is None or u7 < 70.0)):
        return "fast", "idle"

    # Priority 16: early window warm-up.
    if s5 == "early" or s7 == "early":
        return "early", "idle"

    # Priority 17: smooth default cruise.
    return "idle", "idle"


def _lookup_dialogue_entry(
    agent_key: str,
    mood_id: str,
    *,
    lang: str = i18n.DEFAULT_LANG,
) -> dict[str, Any]:
    """Resolve `agent -> mood_id` from `locales/{lang}.json` with fallback to built-in pools."""
    loc_entry = i18n.get_character_mood_entry(agent_key, mood_id, lang)
    if loc_entry is not None:
        return loc_entry
    agent_pool = DIALOGUE_POOLS.get(agent_key)
    if agent_pool and mood_id in agent_pool:
        return agent_pool[mood_id]
    default_pool = DIALOGUE_POOLS["default"]
    if mood_id in default_pool:
        return default_pool[mood_id]
    return default_pool["idle"]


def _character_stage_context(
    agent_key: str,
    items: list[ProviderQuota],
    now_ts: float,
    *,
    fleet: FleetSummary | None = None,
    pose_mode: str = "auto",
    locked_pose: str | None = None,
    rotator: DialogueRotator | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> tuple[str, str, str, str]:
    """Return `(mood_id, headline, speech, detail)` driven by 18-state quota routing."""
    summary = fleet if fleet is not None else summarize_fleet(items, now_ts)
    match = next((it for it in items if _provider_to_agent_key(it.name) == agent_key), None)

    has_error = bool(match is not None and match.error)
    windows = match.windows if match is not None else []
    by_label = {w.label: w for w in windows}
    w5 = by_label.get("5h")
    w7 = by_label.get("7d")
    has_windows = (w5 is not None) or (w7 is not None)

    a5 = _analyze_window(w5, now_ts) if w5 else None
    a7 = _analyze_window(w7, now_ts) if w7 else None
    u5 = _effective_used_pct(w5, now_ts) if w5 else None
    u7 = _effective_used_pct(w7, now_ts) if w7 else None
    left5 = max(0.0, 100.0 - u5) if u5 is not None else None
    left7 = max(0.0, 100.0 - u7) if u7 is not None else None

    idle_lbl = i18n.t("hud.reset.idle", lang)
    na_lbl = i18n.t("stage.detail_na", lang)
    r5 = _format_duration(a5.remaining_secs) if (a5 and a5.remaining_secs is not None) else idle_lbl
    r7 = _format_duration(a7.remaining_secs) if (a7 and a7.remaining_secs is not None) else idle_lbl
    rem7_hours = (a7.remaining_secs / 3600.0) if (a7 and a7.remaining_secs is not None) else None
    elapsed7_hours = max(0.0, min(168.0, 168.0 - rem7_hours)) if rem7_hours is not None else None

    if has_windows:
        p5_str = f"5h {u5:.0f}% ({r5})" if u5 is not None else f"5h {na_lbl}"
        p7_str = f"7d {u7:.0f}% ({r7})" if u7 is not None else f"7d {na_lbl}"
        detail = f"{p5_str} · {p7_str}"
    else:
        detail = match.error if (match and match.error) else i18n.t("stage.detail_no_quota", lang)

    mood_id, _auto_pose = resolve_mood(
        u5=u5,
        u7=u7,
        s5=a5.state if a5 else None,
        s7=a7.state if a7 else None,
        est7=a7.est_pct if a7 else None,
        rem7_hours=rem7_hours,
        elapsed7_hours=elapsed7_hours,
        has_error=has_error,
        has_windows=has_windows,
        fleet_all_cap=summary.all_cap,
        pose_mode=pose_mode,
        locked_pose=locked_pose,
    )

    entry = _lookup_dialogue_entry(agent_key, mood_id, lang=lang)
    lines = entry.get("lines") or [""]
    raw_line = rotator.select(agent_key, mood_id, lines) if rotator is not None else lines[0]

    # Locale templates write `{u5}%`, `{u7}%`, `{left5}%`, `{left7}%`, so pass bare numbers.
    fmt_vars = _SafeFormatDict(
        {
            "u5": f"{u5:.0f}" if u5 is not None else "-",
            "u7": f"{u7:.0f}" if u7 is not None else "-",
            "left5": f"{left5:.0f}" if left5 is not None else "-",
            "left7": f"{left7:.0f}" if left7 is not None else "-",
            "r5": r5,
            "r7": r7,
            "refill": summary.refill_text,
        }
    )
    headline = str(entry.get("headline") or "Mood: Smooth Cruise").format_map(fmt_vars)
    speech = str(raw_line).format_map(fmt_vars)
    return mood_id, headline, speech, detail


def _sync_character_pose(
    char: sprite_stage.LoadedCharacter,
    mood: str,
    pose_override: str | None = None,
) -> str:
    """Sync `char.active_pose` from manual override or live quota mood; return `'auto'` or `'lock'`."""
    if pose_override is not None and char.has_pose(pose_override):
        char.set_pose(pose_override)
        return "lock"
    char.set_pose(char.resolve_pose_for_mood(mood))
    return "auto"


def _cycle_pose_override(
    char: sprite_stage.LoadedCharacter,
    mood: str,
    current_override: str | None,
    *,
    lang: str = i18n.DEFAULT_LANG,
) -> tuple[str | None, str]:
    """Cycle pose override so every keypress immediately changes pose and wraps cleanly back to `auto`."""
    poses = char.available_poses
    if len(poses) <= 1:
        pose_lbl = i18n.t(f"stage.pose.{char.active_pose}", lang)
        return None, i18n.t("note.pose_single", lang, pose=pose_lbl, name=char.name)

    auto_pose = char.resolve_pose_for_mood(mood)
    if current_override is None or current_override not in poses:
        next_pose = poses[(poses.index(auto_pose) + 1) % len(poses)]
        pose_lbl = i18n.t(f"stage.pose.{next_pose}", lang)
        return next_pose, i18n.t("note.pose_locked", lang, pose=pose_lbl)

    next_pose = poses[(poses.index(current_override) + 1) % len(poses)]
    if next_pose == auto_pose:
        pose_lbl = i18n.t(f"stage.pose.{auto_pose}", lang)
        return None, i18n.t("note.pose_auto", lang, pose=pose_lbl)
    pose_lbl = i18n.t(f"stage.pose.{next_pose}", lang)
    return next_pose, i18n.t("note.pose_locked", lang, pose=pose_lbl)


def _format_hit_col(
    win: WindowQuota,
    analysis: PaceAnalysis,
    *,
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Format fixed-width 10-col Cap ETA column (`safe` / `in 18m` / `MAXED!`)."""
    if analysis.state in ("unused", "early", "unknown"):
        return f"{ANSI_DIM}{i18n.pad_right(i18n.t('hud.eta.none', lang), 10)}{ANSI_RESET}"
    if analysis.hit_secs is None:
        return f"{ANSI_DIM}{i18n.pad_right(i18n.t('hud.eta.safe', lang), 10)}{ANSI_RESET}"
    if analysis.hit_secs <= 0.0:
        return f"{ANSI_BOLD}{ANSI_BRIGHT_RED}{i18n.pad_right(i18n.t('hud.eta.maxed', lang), 10)}{ANSI_RESET}"
    label = i18n.t("hud.eta.in", lang, dur=_format_duration(analysis.hit_secs))
    urgent = win.used_pct >= 85.0 or (
        analysis.hit_secs < (3600 if win.duration_seconds <= 6 * 3600 else 12 * 3600)
    )
    color = ANSI_BRIGHT_RED if urgent else ANSI_YELLOW
    return f"{color}{i18n.pad_right(label, 10)}{ANSI_RESET}"


def _render_stats_stage_lines(
    summary: dict[str, Any],
    *,
    rows: int = sprite_stage.STAGE_ROWS,
    lang: str = i18n.DEFAULT_LANG,
) -> list[str]:
    """Render permanent all-time cumulative token & estimated USD analytics in the lower stage."""
    al = summary["all_by_agent"]
    w7 = summary["week_by_agent"]
    td = summary["today_by_agent"]

    total_all_in = sum(al[a]["input"] + al[a]["cache_write"] for a in history_store.AGENTS)
    total_all_out = sum(al[a]["output"] for a in history_store.AGENTS)
    total_all_cache = sum(al[a]["cache_read"] for a in history_store.AGENTS)
    total_all_turns = sum(al[a]["turns"] for a in history_store.AGENTS)
    total_all_usd = sum(al[a]["est_usd"] for a in history_store.AGENTS)
    total_7d_usd = sum(w7[a]["est_usd"] for a in history_store.AGENTS)
    total_today_usd = sum(td[a]["est_usd"] for a in history_store.AGENTS)

    agent_ansi = {
        "Gemini": ANSI_MAGENTA,
        "Codex": ANSI_BRIGHT_CYAN,
        "Claude": ANSI_BRIGHT_YELLOW,
    }

    summary_paren = i18n.t(
        "stats.summary_paren",
        lang,
        usd_7d=history_store.format_usd(total_7d_usd),
        usd_today=history_store.format_usd(total_today_usd),
    )
    hdr = (
        f" {ANSI_DIM}"
        f"{i18n.pad_right(i18n.t('stats.col.agent', lang), 7)} "
        f"{i18n.pad_right(i18n.t('stats.col.share', lang), 15)} "
        f"{i18n.pad_left(i18n.t('stats.col.input', lang), 8)} "
        f"{i18n.pad_left(i18n.t('stats.col.output', lang), 8)} "
        f"{i18n.pad_left(i18n.t('stats.col.cache_rd', lang), 9)} "
        f"{i18n.pad_left(i18n.t('stats.col.turns', lang), 6)} "
        f"{i18n.pad_left(i18n.t('stats.col.usd', lang), 10)}"
        f"{ANSI_RESET}"
    )

    out: list[str] = [
        f" {ANSI_BOLD}{ANSI_CYAN}{i18n.t('stats.title', lang)}{ANSI_RESET}  "
        f"{ANSI_BOLD}{ANSI_BRIGHT_GREEN}{history_store.format_usd(total_all_usd)}{ANSI_RESET} "
        f"{ANSI_DIM}{summary_paren}{ANSI_RESET}",
        "",
        hdr,
    ]

    for ag in history_store.AGENTS:
        ba = al[ag]
        share = (ba["est_usd"] / total_all_usd * 100.0) if total_all_usd > 0 else 0.0
        filled = max(0, min(10, int(round(share / 100.0 * 10))))
        col = agent_ansi[ag]
        bar = f"{col}{'█' * filled}{ANSI_DIM}{'░' * (10 - filled)}{ANSI_RESET}"
        in_tok = ba["input"] + ba["cache_write"]
        out.append(
            f" {ANSI_BOLD}{col}{i18n.pad_right(ag, 7)}{ANSI_RESET} [{bar}]{share:3.0f}% "
            f"{history_store.format_tokens(in_tok):>8} "
            f"{ANSI_BOLD}{history_store.format_tokens(ba['output']):>8}{ANSI_RESET} "
            f"{ANSI_DIM}{history_store.format_tokens(ba['cache_read']):>9}{ANSI_RESET} "
            f"{ba['turns']:>6} "
            f"{ANSI_BOLD}{ANSI_BRIGHT_GREEN}{history_store.format_usd(ba['est_usd']):>10}{ANSI_RESET}"
        )

    out.append(
        f" {ANSI_BOLD}{ANSI_WHITE}{i18n.pad_right(i18n.t('stats.row.total', lang), 7)}{ANSI_RESET} {'':<16}"
        f"{ANSI_BOLD}{history_store.format_tokens(total_all_in):>8} "
        f"{history_store.format_tokens(total_all_out):>8} "
        f"{ANSI_DIM}{history_store.format_tokens(total_all_cache):>9}{ANSI_RESET} "
        f"{ANSI_BOLD}{total_all_turns:>6} "
        f"{ANSI_BRIGHT_GREEN}{history_store.format_usd(total_all_usd):>10}{ANSI_RESET}"
    )

    out.append("")
    out.append(f" {ANSI_BOLD}{ANSI_WHITE}{i18n.t('stats.sec.daily', lang)}{ANSI_RESET}")
    last7_days = summary["day_labels"][-7:]
    daily_nc = summary["daily_non_cache"]
    day_totals = [sum(daily_nc[d].values()) for d in last7_days]
    max_day = max(day_totals) if any(day_totals) else 1
    short_tag = {"Gemini": "G", "Codex": "X", "Claude": "C"}
    bar_w = 28
    for d, tot in zip(last7_days, day_totals):
        segs: list[str] = []
        used_cells = 0
        for ag in history_store.AGENTS:
            val = daily_nc[d].get(ag, 0)
            c = int(round((val / max_day) * bar_w)) if max_day > 0 and val > 0 else 0
            if val > 0 and c == 0:
                c = 1
            if used_cells + c > bar_w:
                c = max(0, bar_w - used_cells)
            if c > 0:
                segs.append(f"{agent_ansi[ag]}{'█' * c}{ANSI_RESET}")
                used_cells += c
        if used_cells < bar_w:
            segs.append(f"{ANSI_DIM}{'░' * (bar_w - used_cells)}{ANSI_RESET}")
        detail_parts = " ".join(
            f"{agent_ansi[ag]}{short_tag[ag]}:{history_store.format_tokens(daily_nc[d][ag])}{ANSI_RESET}"
            for ag in history_store.AGENTS
            if daily_nc[d][ag] > 0
        )
        out.append(f" {ANSI_DIM}{d[5:]}{ANSI_RESET} [{''.join(segs)}] {history_store.format_tokens(tot):>7}  {detail_parts}")

    out.append("")
    out.append(f" {ANSI_BOLD}{ANSI_WHITE}{i18n.t('stats.sec.top_models', lang)}{ANSI_RESET}")
    top_models = summary["top_models_all"][:5]
    in_lbl = i18n.t("stats.model.in", lang)
    out_lbl = i18n.t("stats.model.out", lang)
    if top_models:
        for m in top_models:
            col = agent_ansi.get(m["agent"], ANSI_WHITE)
            in_m = m["input"] + m["cache_write"]
            out.append(
                f" {col}{m['agent']:<7}{ANSI_RESET} {m['model']:<25.25} "
                f"{in_lbl} {history_store.format_tokens(in_m):>7}  "
                f"{out_lbl} {history_store.format_tokens(m['output']):>7}  "
                f"{ANSI_BRIGHT_GREEN}{history_store.format_usd(m['est_usd']):>9}{ANSI_RESET}"
            )
    else:
        out.append(f" {ANSI_DIM}{i18n.t('stats.empty.events', lang)}{ANSI_RESET}")

    out.append("")
    out.append(f" {ANSI_BOLD}{ANSI_WHITE}{i18n.t('stats.sec.burn_rate', lang)}{ANSI_RESET}")
    fastest = summary.get("fastest_models_all") or []
    if fastest:
        for m in fastest[:5]:
            col = agent_ansi.get(m["agent"], ANSI_WHITE)
            out.append(
                f" {col}{m['agent']:<7}{ANSI_RESET} {m['model']:<25.25} "
                f"{ANSI_BOLD}{ANSI_BRIGHT_YELLOW}{history_store.format_tokens(int(m['tok_per_min'])):>7}/m{ANSI_RESET}  "
                f"{out_lbl} {history_store.format_tokens(int(m['out_per_min'])):>6}/m  "
                f"{ANSI_DIM}({m['active_mins']:.0f}m){ANSI_RESET}"
            )
    else:
        out.append(f" {ANSI_DIM}{i18n.t('stats.empty.rate', lang)}{ANSI_RESET}")

    while len(out) < rows - 2:
        out.append("")
    out.append(f" {ANSI_DIM}{i18n.t('stats.footer.jsonl', lang, n=summary['total_events'])}{ANSI_RESET}")
    out.append(f" {ANSI_BOLD}[S]{ANSI_RESET} {i18n.t('stats.keys.back', lang)}")
    return out[:rows]


def render_report(
    items: list[ProviderQuota],
    *,
    status_note: str | None = None,
    interactive: bool = False,
    characters: dict[str, sprite_stage.LoadedCharacter] | None = None,
    active_agent: str = "gemini",
    graphics_mode: str = "halfblock",
    size_preset_index: int = sprite_stage.DEFAULT_SIZE_PRESET_INDEX,
    pose_override: str | None = None,
    dialogue_rotator: DialogueRotator | None = None,
    stats_summary: dict[str, Any] | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> tuple[str, sprite_stage.StageRenderResult | None, int]:
    """Render the HUD string plus optional `StageRenderResult` and its 1-based stage start row."""
    now_ts = time.time()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    width = 84

    legend = (
        f"{ANSI_GREEN}█{ANSI_RESET}{ANSI_DIM} {i18n.t('hud.legend.used', lang)}  "
        f"{ANSI_BOLD}{ANSI_WHITE}│{ANSI_RESET}{ANSI_DIM} {i18n.t('hud.legend.pace', lang)}  "
        f"{ANSI_MAGENTA}▒◆{ANSI_RESET}{ANSI_DIM}/{ANSI_BRIGHT_YELLOW}»{ANSI_RESET}{ANSI_DIM} {i18n.t('hud.legend.est', lang)}{ANSI_RESET}"
    )
    col_header = (
        f" {ANSI_DIM}"
        f"{i18n.pad_right(i18n.t('hud.col.agent', lang), 6)} "
        f"{i18n.pad_right(i18n.t('hud.col.win', lang), 3)} "
        f"{i18n.pad_right(i18n.t('hud.col.progress', lang), 19)} "
        f"{i18n.pad_left(i18n.t('hud.col.used', lang), 6)} "
        f"{i18n.pad_right(i18n.t('hud.col.pace_est', lang), 13)} "
        f"{i18n.pad_right(i18n.t('hud.col.reset', lang), 6)} "
        f"{i18n.pad_right(i18n.t('hud.col.cap_eta', lang), 10)} "
        f"{i18n.t('hud.col.source', lang)}"
        f"{ANSI_RESET}"
    )
    lines: list[str] = [
        f"{ANSI_BOLD}{ANSI_CYAN} {i18n.t('hud.title', lang)}{ANSI_RESET}      {ANSI_DIM}{now_str}{ANSI_RESET}    {legend}",
        f"{ANSI_DIM}{'─' * width}{ANSI_RESET}",
    ]
    if items:
        lines.append(col_header)

    for group_idx, item in enumerate(items):
        if group_idx > 0:
            lines.append("")
        header_label = item.name
        age_str = _format_age(item.updated_at, now_ts, lang=lang)
        meta = _format_source_meta(item.source, age_str, lang=lang)

        if item.error and not item.windows:
            lines.append(
                f" {ANSI_BOLD}{header_label:<6}{ANSI_RESET} {ANSI_YELLOW}{i18n.truncate_display(item.error, 70)}{ANSI_RESET}"
            )
            continue

        for idx, win in enumerate(item.windows):
            eff_used = _effective_used_pct(win, now_ts)
            analysis = _analyze_window(win, now_ts)
            name_col = f"{ANSI_BOLD}{header_label:<6}{ANSI_RESET}" if idx == 0 else " " * 6
            bar = _render_hud_bar(win, analysis, width=18, used_pct=eff_used)
            pct_color = (
                ANSI_BRIGHT_RED
                if eff_used >= 85.0
                else (ANSI_BRIGHT_YELLOW if analysis.state == "fast" else ANSI_GREEN)
            )
            status_col = _format_status_col(analysis, lang=lang)

            if analysis.remaining_secs is None:
                reset_str = f"{ANSI_DIM}{i18n.pad_right(i18n.t('hud.reset.idle', lang), 6)}{ANSI_RESET}"
            elif analysis.remaining_secs <= 0:
                reset_str = f"{ANSI_BRIGHT_GREEN}{i18n.pad_right(i18n.t('hud.reset.now', lang), 6)}{ANSI_RESET}"
            else:
                reset_str = f"{ANSI_DIM}{i18n.pad_right(_format_duration(analysis.remaining_secs), 6)}{ANSI_RESET}"

            hit_col = _format_hit_col(win, analysis, lang=lang)
            meta_col = f" {ANSI_DIM}({meta}){ANSI_RESET}" if idx == 0 and meta else ""
            lines.append(
                f" {name_col} {win.label:<2} [{bar}] {pct_color}{eff_used:5.1f}%{ANSI_RESET} "
                f"{status_col} {reset_str} {hit_col}{meta_col}"
            )

    fleet = summarize_fleet(items, now_ts) if items else None
    lines.append(f"{ANSI_DIM}{'─' * width}{ANSI_RESET}")
    if items:
        lines.append(_render_fleet_line(items, now_ts, fleet=fleet, lang=lang))
        rec = _pick_use_next(items, now_ts, fleet=fleet, lang=lang)
        prefix = i18n.t("coach.prefix", lang)
        max_rec_cols = max(20, width - i18n.display_width(prefix) - 2)
        lines.append(
            f" {ANSI_BOLD}{ANSI_BRIGHT_GREEN}{prefix}{ANSI_RESET} {i18n.truncate_display(rec, max_rec_cols)}"
        )
    else:
        lines.append(f" {ANSI_DIM}{i18n.t('hud.empty_snapshot', lang)}{ANSI_RESET}")
        lines.append("")
    if status_note:
        lines.append(f" {ANSI_CYAN}{i18n.truncate_display(status_note, width - 2)}{ANSI_RESET}")
    elif interactive:
        lang_tag = i18n.LANG_LABELS.get(lang, lang.upper())
        drag_hint = (
            f"  {ANSI_BOLD}{i18n.t('bar.drag_key', lang)}{ANSI_RESET} {i18n.t('bar.drag', lang)}"
            if os.name == "nt"
            else ""
        )
        lines.append(
            f" {ANSI_BOLD}[R]{ANSI_RESET} {i18n.t('bar.refresh', lang)}  "
            f"{ANSI_BOLD}[S]{ANSI_RESET} {i18n.t('bar.stats', lang)}  "
            f"{ANSI_BOLD}[L]{ANSI_RESET} {lang_tag}{drag_hint}  "
            f"{ANSI_BOLD}[Q]{ANSI_RESET} {i18n.t('bar.quit', lang)}"
        )

    stage_result: sprite_stage.StageRenderResult | None = None
    stage_start_row = len(lines) + 2
    if stats_summary is not None:
        lines.append(f"{ANSI_DIM}{'─' * width}{ANSI_RESET}")
        stage_start_row = len(lines) + 1
        lines.extend(_render_stats_stage_lines(stats_summary, lang=lang))
    elif characters is not None:
        lines.append(f"{ANSI_DIM}{'─' * width}{ANSI_RESET}")
        stage_start_row = len(lines) + 1
        active_char = characters.get(active_agent)
        if active_char is not None and pose_override is not None and active_char.has_pose(pose_override):
            pose_mode = "lock"
            locked_pose: str | None = pose_override
            active_char.set_pose(pose_override)
        else:
            pose_mode = "auto"
            locked_pose = None
        mood, headline, speech, detail = _character_stage_context(
            active_agent,
            items,
            now_ts,
            fleet=fleet,
            pose_mode=pose_mode,
            locked_pose=locked_pose,
            rotator=dialogue_rotator,
            lang=lang,
        )
        if pose_mode == "auto" and active_char is not None and active_char.has_rig:
            active_char.set_pose(active_char.resolve_pose_for_mood(mood))
        stage_result = sprite_stage.render_stage_lines(
            active_key=active_agent,
            characters=characters,
            headline=headline,
            speech=speech,
            detail=detail,
            graphics_mode=graphics_mode,
            size_preset_index=size_preset_index,
            pose_mode=pose_mode,
            lang=lang,
        )
        lines.extend(stage_result.lines)

    return "\n".join(lines), stage_result, stage_start_row


def _poll_key(timeout: float = 0.015) -> str | None:
    """Non-blocking single keypress reader with sub-2ms Windows resolution (ignores VT mouse bursts)."""
    if os.name == "nt":
        import msvcrt

        deadline = time.perf_counter() + max(0.0, timeout)
        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    return None
                # Ignore VT mouse/escape sequences (e.g. \x1b[M... or \x1b[<...M) while preserving bare Esc.
                if ch == "\x1b":
                    time.sleep(0.004)
                    if msvcrt.kbhit():
                        while msvcrt.kbhit():
                            msvcrt.getwch()
                        return None
                return ch
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                return None
            time.sleep(min(0.002, remaining))

    import select

    ready, _, _ = select.select([sys.stdin], [], [], max(0.0, timeout))
    if not ready:
        return None
    return sys.stdin.read(1)


def run_tui(*, timeout: float = 15.0, graphics_pref: str = "auto", lang_pref: str = "auto") -> int:
    """Run alternate-screen interactive TUI driven by `pixel-animator-v1` + LRU graphics cache."""
    items: list[ProviderQuota] = []
    characters = sprite_stage.load_all_characters(SPRITES_DIR)
    active_agent = "gemini"
    lang = i18n.resolve_language(lang_pref, data_dir=DATA_DIR)
    detected_mode = sprite_stage.detect_graphics_mode(graphics_pref)
    graphics_mode = detected_mode
    size_preset_index = sprite_stage.DEFAULT_SIZE_PRESET_INDEX
    pose_overrides: dict[str, str | None] = {}
    dialogue_rotator = DialogueRotator()
    show_stats = False
    stats_summary: dict[str, Any] | None = None
    refresh_gen = 0
    last_layout_sig: tuple[Any, ...] | None = None
    last_state_sig: tuple[Any, ...] | None = None
    banner_note: str | None = None
    banner_until: float = 0.0
    mouth_revert_at: float | None = None
    win_helper = _WindowsBorderlessHelper(WINDOW_TITLE)

    def _draw(
        override_note: str | None = None,
        *,
        force_full: bool = False,
        update_hud: bool = True,
    ) -> bool:
        """Render HUD + mascot stage; returns True if a graphic cache-miss encode occurred."""
        nonlocal last_layout_sig, last_state_sig
        active_note = override_note if override_note is not None else banner_note
        rendered, stage_res, stage_start_row = render_report(
            items,
            status_note=active_note,
            interactive=True,
            characters=None if show_stats else characters,
            active_agent=active_agent,
            graphics_mode=graphics_mode,
            size_preset_index=size_preset_index,
            pose_override=pose_overrides.get(active_agent),
            dialogue_rotator=dialogue_rotator,
            stats_summary=stats_summary if show_stats else None,
            lang=lang,
        )
        all_lines = rendered.splitlines()
        layout_sig = (show_stats, active_agent, graphics_mode, size_preset_index, refresh_gen, stage_start_row, lang)
        state_sig = stage_res.state_sig if stage_res is not None else ()
        graphic_payload = stage_res.graphic_payload if stage_res is not None else None

        # Fast path 1: Sixel/Kitty canvas is unchanged -> update only upper HUD + right info panel.
        if (
            not force_full
            and not show_stats
            and stage_res is not None
            and graphic_payload is not None
            and last_layout_sig == layout_sig
            and last_state_sig == state_sig
            and stage_start_row > 1
        ):
            parts: list[str] = ["\x1b[?2026h"]
            if update_hud:
                hud_only = "\n".join(f"{line}\x1b[K" for line in all_lines[: stage_start_row - 1])
                parts.append(f"\x1b[H{hud_only}")
            for row_idx, r_text in enumerate(stage_res.right_lines):
                parts.append(f"\x1b[{stage_start_row + row_idx};{sprite_stage.STAGE_RIGHT_COL}H{r_text}\x1b[K")
            parts.append("\x1b[H\x1b[?2026l")
            sys.stdout.write("".join(parts))
            sys.stdout.flush()
            return False

        # Fast path 2: Sixel P2=0 animation tick -> overwrite Sixel rectangle + right panel in-place (zero flicker).
        if (
            not force_full
            and not show_stats
            and graphics_mode == "sixel"
            and stage_res is not None
            and graphic_payload is not None
            and last_layout_sig == layout_sig
            and stage_start_row > 1
        ):
            parts = ["\x1b[?2026h"]
            if update_hud:
                hud_only = "\n".join(f"{line}\x1b[K" for line in all_lines[: stage_start_row - 1])
                parts.append(f"\x1b[H{hud_only}")
            for row_idx, r_text in enumerate(stage_res.right_lines):
                parts.append(f"\x1b[{stage_start_row + row_idx};{sprite_stage.STAGE_RIGHT_COL}H{r_text}\x1b[K")
            cap_row = stage_start_row + sprite_stage.STAGE_ROWS - 1
            parts.append(f"\x1b[{cap_row};2H{stage_res.caption_line}")
            parts.append(f"\x1b[{stage_start_row + 1};4H{graphic_payload}\x1b[H\x1b[?2026l")
            sys.stdout.write("".join(parts))
            sys.stdout.flush()
            last_state_sig = state_sig
            return not stage_res.cache_hit

        # Full synchronized redraw (startup, stats switch, mode/size/agent change, Kitty, or halfblock).
        clear_kitty = "\x1b_Ga=d,d=A,q=2;\x1b\\" if detected_mode == "kitty" else ""
        framed = "\n".join(f"{line}\x1b[K" for line in all_lines)
        buf = f"\x1b[?2026h{clear_kitty}\x1b[H{framed}\x1b[J"
        if graphic_payload is not None and not show_stats:
            buf += f"\x1b[{stage_start_row + 1};4H{graphic_payload}\x1b[H"
        buf += "\x1b[?2026l"
        sys.stdout.write(buf)
        sys.stdout.flush()
        last_layout_sig = layout_sig
        last_state_sig = state_sig
        return bool(stage_res is not None and not stage_res.cache_hit)

    old_termios = None
    if os.name != "nt" and sys.stdin.isatty():
        import termios
        import tty

        old_termios = termios.tcgetattr(sys.stdin.fileno())
        tty.setcbreak(sys.stdin.fileno())

    try:
        _set_windows_timer_resolution(True)
        mouse_on = "\x1b[?1000h" if os.name == "nt" else ""
        sys.stdout.write(f"\x1b]0;{WINDOW_TITLE}\x07\x1b[?1049h\x1b[?25l{mouse_on}")
        sys.stdout.flush()
        win_helper.start()

        items = _load_last_snapshot()
        _draw(force_full=True)
        last_tick = time.perf_counter()
        last_clock_at = last_tick

        while True:
            active_char = characters.get(active_agent)
            next_ms = active_char.next_deadline_ms() if (active_char is not None and not show_stats) else None
            if next_ms is not None:
                poll_timeout = min(0.015, max(0.001, next_ms / 1000.0))
            else:
                poll_timeout = 0.05

            now_pre = time.perf_counter()
            if mouth_revert_at is not None:
                poll_timeout = min(poll_timeout, max(0.001, mouth_revert_at - now_pre))
            if banner_note is not None:
                poll_timeout = min(poll_timeout, max(0.001, banner_until - now_pre))

            key = _poll_key(poll_timeout)
            if key is not None:
                lower = key.lower()
                if lower in ("q", "\x1b", "\x03"):
                    break
                if lower == "r":
                    _draw(i18n.t("note.refreshing", lang), force_full=True)
                    i18n.clear_cache()
                    characters = sprite_stage.load_all_characters(SPRITES_DIR)
                    items = fetch_all(timeout=timeout)
                    if show_stats:
                        stats_summary = history_store.summarize_history(DATA_DIR)
                    refresh_gen += 1
                    dialogue_rotator.request_rotate(active_agent)
                    cur_char = characters.get(active_agent)
                    if cur_char is not None and cur_char.has_rig:
                        cur_mood, _, _, _ = _character_stage_context(
                            active_agent, items, time.time(), pose_mode="auto", lang=lang
                        )
                        _sync_character_pose(cur_char, cur_mood, pose_overrides.get(active_agent))
                        if cur_char.trigger_refresh_reaction():
                            mouth_revert_at = time.perf_counter() + 3.5
                        else:
                            mouth_revert_at = None
                    banner_note = None
                    _draw(force_full=True)
                    last_tick = time.perf_counter()
                    last_clock_at = last_tick
                    continue
                if lower == "s":
                    show_stats = not show_stats
                    if show_stats:
                        _draw(i18n.t("note.syncing_stats", lang), force_full=True)
                        history_store.sync_token_history(DATA_DIR)
                        stats_summary = history_store.summarize_history(DATA_DIR)
                    _draw(force_full=True)
                    last_tick = time.perf_counter()
                    last_clock_at = last_tick
                    continue
                if lower == "l":
                    lang = i18n.next_language(lang)
                    i18n.save_lang(DATA_DIR, lang)
                    banner_note = i18n.t(
                        "note.lang_switched", lang, label=i18n.LANG_LABELS.get(lang, lang.upper())
                    )
                    banner_until = time.perf_counter() + 2.0
                    _draw(force_full=True)
                    last_tick = time.perf_counter()
                    last_clock_at = last_tick
                    continue
                if lower == "p":
                    if not show_stats and active_char is not None and active_char.has_rig:
                        cur_mood, _, _, _ = _character_stage_context(
                            active_agent, items, time.time(), pose_mode="auto", lang=lang
                        )
                        new_override, pose_note = _cycle_pose_override(
                            active_char, cur_mood, pose_overrides.get(active_agent), lang=lang
                        )
                        pose_overrides[active_agent] = new_override
                        _sync_character_pose(active_char, cur_mood, new_override)
                        mouth_revert_at = None
                        banner_note = pose_note
                        banner_until = time.perf_counter() + 2.0
                        _draw(force_full=True)
                        last_tick = time.perf_counter()
                    continue
                if lower == "m":
                    if not show_stats and active_char is not None and active_char.has_rig:
                        cycled = active_char.cycle_state_tracks()
                        if cycled:
                            mouth_revert_at = None
                            banner_note = i18n.t("note.expression", lang, expr=cycled)
                            banner_until = time.perf_counter() + 2.0
                            if _draw(force_full=False, update_hud=True):
                                last_tick = time.perf_counter()
                        else:
                            pose_lbl = i18n.t(f"stage.pose.{active_char.active_pose}", lang)
                            banner_note = i18n.t(
                                "note.no_state_track", lang, name=active_char.name, pose=pose_lbl
                            )
                            banner_until = time.perf_counter() + 2.0
                            _draw(force_full=False, update_hud=True)
                    continue
                if lower == "n":
                    # Dialogue is plain text, so this works with or without a loaded rig.
                    if not show_stats:
                        dialogue_rotator.request_rotate(active_agent)
                        banner_note = i18n.t("note.dialogue", lang)
                        banner_until = time.perf_counter() + 2.0
                        if _draw(force_full=False, update_hud=True):
                            last_tick = time.perf_counter()
                    continue
                if lower in ("t", " "):
                    if not show_stats and active_char is not None and active_char.has_rig:
                        if active_char.trigger_all_random():
                            if _draw(force_full=False, update_hud=False):
                                last_tick = time.perf_counter()
                    continue
                if key in ("+", "="):
                    if not show_stats and size_preset_index < len(sprite_stage.GRAPHIC_SIZE_PRESETS) - 1:
                        size_preset_index += 1
                        _draw(force_full=True)
                        last_tick = time.perf_counter()
                    continue
                if key in ("-", "_"):
                    if not show_stats and size_preset_index > 0:
                        size_preset_index -= 1
                        _draw(force_full=True)
                        last_tick = time.perf_counter()
                    continue
                if lower in ("1", "2", "3"):
                    show_stats = False
                    active_agent = sprite_stage.AGENT_ORDER[int(lower) - 1]
                    mouth_revert_at = None
                    _draw(force_full=True)
                    last_tick = time.perf_counter()
                    last_clock_at = last_tick
                    continue
                if key == "\t":
                    show_stats = False
                    idx = (sprite_stage.AGENT_ORDER.index(active_agent) + 1) % len(sprite_stage.AGENT_ORDER)
                    active_agent = sprite_stage.AGENT_ORDER[idx]
                    mouth_revert_at = None
                    _draw(force_full=True)
                    last_tick = time.perf_counter()
                    last_clock_at = last_tick
                    continue

            now_p = time.perf_counter()
            delta_ms = min(250.0, max(0.0, (now_p - last_tick) * 1000.0))
            last_tick = now_p

            banner_cleared = False
            if banner_note is not None and now_p >= banner_until:
                banner_note = None
                banner_cleared = True

            mouth_reverted = False
            if mouth_revert_at is not None and now_p >= mouth_revert_at:
                mouth_revert_at = None
                if active_char is not None and active_char.has_rig:
                    mouth_reverted = active_char.set_state("mouth", "idle")

            anim_changed = False
            if not show_stats and active_char is not None and active_char.has_rig:
                anim_changed = active_char.advance(delta_ms)

            clock_due = (now_p - last_clock_at) >= 1.0
            if anim_changed or mouth_reverted or banner_cleared or clock_due:
                # Re-anchor clock before drawing; if a first-time cache miss encode runs,
                # reset `last_tick` immediately afterwards so encode latency never drops the next short frame.
                cache_miss = _draw(force_full=False, update_hud=(clock_due or banner_cleared))
                if clock_due:
                    last_clock_at = now_p
                if cache_miss:
                    last_tick = time.perf_counter()
    except KeyboardInterrupt:
        pass
    finally:
        win_helper.stop()
        _set_windows_timer_resolution(False)
        if old_termios is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_termios)
        mouse_off = "\x1b[?1000l" if os.name == "nt" else ""
        sys.stdout.write(f"{mouse_off}\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    return 0


def main() -> int:
    """CLI entry point supporting one-shot output, JSON export, HTML charts, and interactive TUI."""
    _enable_windows_ansi()
    parser = argparse.ArgumentParser(description="Check 5h/7d quota usage and permanent token history for Gemini, Codex, and Claude.")
    parser.add_argument("--tui", "-i", action="store_true", help="launch interactive single-key TUI")
    parser.add_argument(
        "--graphics",
        choices=("auto", "sixel", "kitty", "halfblock"),
        default="auto",
        help="sprite rendering backend (default: auto)",
    )
    parser.add_argument(
        "--lang",
        choices=("auto", *i18n.SUPPORTED_LANGS),
        default="auto",
        help="display language: auto, en, zh, ko, ja (default: auto)",
    )
    parser.add_argument("--report", action="store_true", help="sync local read-only token logs and open interactive HTML charts")
    parser.add_argument("--no-open", action="store_true", help="with --report, generate HTML without opening browser")
    parser.add_argument("--sync-tokens", action="store_true", help="sync local CLI token logs into the unified database and exit")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print normalized JSON and exit")
    parser.add_argument("--mcp", action="store_true", help="run as an MCP stdio server (quota status, handoffs, hot memories, work journal)")
    parser.add_argument(
        "--install-git-hook", metavar="REPO",
        help="install the post-commit activity journal hook into one git repository and exit",
    )
    parser.add_argument(
        "--install-git-hooks-global", action="store_true",
        help="point git's global core.hooksPath at a QuotaHUD-managed hooks dir: journals every "
             "commit in every repo (present and future) and delegates to each repo's own hooks",
    )
    parser.add_argument(
        "--clean-legacy", action="store_true",
        help="delete the frozen pre-0.1.2 JSONL/JSON backups (only after their one-time import)",
    )
    parser.add_argument(
        "--vacuum", action="store_true",
        help="checkpoint the WAL and VACUUM the database to reclaim disk space",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="per-provider probe timeout in seconds")
    parser.add_argument("--version", action="version", version=f"QuotaHUD {__version__}")
    args = parser.parse_args()

    if args.clean_legacy:
        result = storage.clean_legacy_files(DATA_DIR)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.vacuum:
        before = storage.get_storage(DATA_DIR).db_path.stat().st_size
        storage.get_storage(DATA_DIR).vacuum()
        after = storage.get_storage(DATA_DIR).db_path.stat().st_size
        print(json.dumps({"ok": True, "db_bytes_before": before, "db_bytes_after": after}, indent=2))
        return 0

    if args.install_git_hook or args.install_git_hooks_global:
        import git_hook_logger  # noqa: PLC0415 (lazy: avoid import cost on every HUD start)

        if args.install_git_hooks_global:
            result = git_hook_logger.install_global_hooks(DATA_DIR)
        else:
            result = git_hook_logger.install_hook(args.install_git_hook)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.mcp:
        import mcp_server  # noqa: PLC0415 (lazy: avoid import cost on every HUD start)

        return mcp_server.serve(DATA_DIR)

    resolved_lang = i18n.resolve_language(args.lang, data_dir=DATA_DIR)

    if args.sync_tokens:
        added = history_store.sync_token_history(DATA_DIR)
        print(json.dumps({"data_dir": str(DATA_DIR), "added_events": added}, indent=2))
        return 0

    if args.report:
        added = history_store.sync_token_history(DATA_DIR)
        report_path = history_store.generate_html_report(DATA_DIR, lang=resolved_lang)
        print(f"Synced {sum(added.values())} new token events -> {report_path}")
        if not args.no_open:
            try:
                webbrowser.open(report_path.as_uri())
            except Exception:
                pass
        return 0

    if args.tui:
        return run_tui(timeout=args.timeout, graphics_pref=args.graphics, lang_pref=args.lang)

    items = fetch_all(timeout=args.timeout)
    if args.as_json:
        print(json.dumps([asdict(item) for item in items], indent=2))
        return 0

    rendered, _payload, _row = render_report(items, interactive=False, lang=resolved_lang)
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
