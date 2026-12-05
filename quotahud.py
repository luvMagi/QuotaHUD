#!/usr/bin/env python3
"""Cross-platform zero-dependency AI CLI quota HUD (agy, codex, claude).

Uses only official local interfaces and Python's standard library:
- agy:    `agy usage --json` (live official CLI subcommand)
- codex:  `codex app-server` JSON-RPC `account/rateLimits/read` (live official
          protocol, with read-only fallback to `~/.codex/sessions/**/*.jsonl`)
- claude: `~/.cache/ai-quota/claude.json` populated passively by the official
          Claude Code `statusLine` hook (`claude_statusline_hook.py`) — zero
          unofficial OAuth calls and zero ban/429 risk.

Always displays USED % with a 3-signal aviation-style progress bar:
- `█` current used %
- `│` target pace line (where you should be now to utilize 100% by reset)
- `▒◆` / `»` projected end-of-window landing spot at current burn rate
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

# Ensure sibling module import works even when invoked via symlink (~/.local/bin/ai-quota).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import sprite_stage  # noqa: E402

SPRITES_DIR = _SCRIPT_DIR / "sprites"
CACHE_DIR = Path.home() / ".cache" / "quotahud"
CLAUDE_CACHE_PATH = CACHE_DIR / "claude.json"
LEGACY_CLAUDE_CACHE_PATH = Path.home() / ".cache" / "ai-quota" / "claude.json"
WINDOW_POS_PATH = CACHE_DIR / "window_pos.json"
LAST_SNAPSHOT_PATH = CACHE_DIR / "last_snapshot.json"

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
    """Format AGY group names into compact, scannable labels."""
    lower = name.lower()
    if "gemini" in lower:
        return "AGY Gemini"
    if "claude" in lower or "gpt" in lower or "3p" in lower:
        return "AGY 3P"
    return f"AGY {name[:10]}"


def fetch_agy(timeout: float = 15.0) -> list[ProviderQuota]:
    """Fetch live 5h/7d quotas via official `agy usage --json`."""
    binary = _resolve_cli("agy")
    if not binary:
        return [ProviderQuota(name="AGY", windows=[], source="unavailable", error="agy CLI not found on PATH")]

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
        return [ProviderQuota(name="AGY", windows=[], source="timeout", error=f"timed out ({int(timeout)}s)")]
    except OSError as exc:
        return [ProviderQuota(name="AGY", windows=[], source="error", error=str(exc))]

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[:1]
        return [
            ProviderQuota(
                name="AGY",
                windows=[],
                source="error",
                error=detail[0] if detail else f"exit {proc.returncode}",
            )
        ]

    try:
        payload = json.loads(proc.stdout)
        groups = payload.get("command", {}).get("data", {}).get("groups", [])
    except (json.JSONDecodeError, AttributeError) as exc:
        return [ProviderQuota(name="AGY", windows=[], source="error", error=f"invalid JSON: {exc}")]

    if not groups:
        return [ProviderQuota(name="AGY", windows=[], source="live", error="no quota groups returned")]

    now_ts = time.time()
    results: list[ProviderQuota] = []
    for group in groups:
        short_name = _shorten_agy_group(str(group.get("name") or "AGY"))
        # Skip the third-party (Claude/GPT) pool: its quota is too small to be worth tracking
        # and it skews the FLEET sustainability numbers.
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
                    name="CODEX",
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
        return [ProviderQuota(name="CODEX", windows=[], source="unavailable", error="codex CLI not found on PATH")]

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
                    "params": {"clientInfo": {"name": "quotahud", "version": "0.1.0"}},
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
                    name="CODEX",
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
    return [ProviderQuota(name="CODEX", windows=[], source="error", error=err)]


def fetch_claude() -> list[ProviderQuota]:
    """Read Claude 5h/7d quotas passively captured by the official `statusLine` hook.

    Never calls unofficial OAuth endpoints or touches credential files.
    """
    cache_path = CLAUDE_CACHE_PATH if CLAUDE_CACHE_PATH.exists() else LEGACY_CLAUDE_CACHE_PATH
    if not cache_path.exists():
        return [
            ProviderQuota(
                name="CLAUDE",
                windows=[],
                source="waiting",
                error="send 1 Claude Code message to populate official statusLine cache",
            )
        ]

    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [ProviderQuota(name="CLAUDE", windows=[], source="error", error=f"cache read failed: {exc}")]

    rl = data.get("rate_limits")
    if not isinstance(rl, dict):
        return [
            ProviderQuota(
                name="CLAUDE",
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
                name="CLAUDE",
                windows=[],
                source="waiting",
                updated_at=data.get("updated_at"),
                error="rate_limits empty in cache",
            )
        ]

    return [
        ProviderQuota(
            name="CLAUDE",
            windows=windows,
            source="hook",
            updated_at=data.get("updated_at"),
        )
    ]


def _save_last_snapshot(items: list[ProviderQuota]) -> None:
    """Persist the latest quota snapshot so TUI startup renders instantly without querying."""
    try:
        LAST_SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {"saved_at": time.time(), "items": [asdict(item) for item in items]}
        LAST_SNAPSHOT_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _load_last_snapshot() -> list[ProviderQuota]:
    """Load the last persisted quota snapshot (zero subprocess or network calls)."""
    if not LAST_SNAPSHOT_PATH.exists():
        return []
    try:
        data = json.loads(LAST_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        raw_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            return []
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
            src = str(entry.get("source") or "cached")
            if src == "live":
                src = "cached"
            loaded.append(
                ProviderQuota(
                    name=str(entry.get("name") or ""),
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
    """Fetch all three providers concurrently and cache the snapshot locally."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_agy = pool.submit(fetch_agy, timeout)
        f_codex = pool.submit(fetch_codex, timeout)
        f_claude = pool.submit(fetch_claude)
        items = [*f_agy.result(), *f_codex.result(), *f_claude.result()]
    _save_last_snapshot(items)
    return items


def _analyze_window(win: WindowQuota, now_ts: float) -> PaceAnalysis:
    """Compute target pace position, projected end usage, and utilization verdict."""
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
    )


def _format_duration(seconds: float) -> str:
    """Format a positive duration in seconds into compact human text."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours:02d}h"
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m"
    return f"{total}s"


def _format_age(updated_at: float | None, now_ts: float) -> str:
    """Format elapsed time since cache update."""
    if updated_at is None:
        return ""
    age = max(0.0, now_ts - updated_at)
    if age < 60:
        return "now"
    return _format_duration(age)


def _render_hud_bar(win: WindowQuota, analysis: PaceAnalysis, *, width: int = 20) -> str:
    """Render 3-signal HUD bar: `█` current, `│` target pace, `▒◆`/`»` projection."""
    now_cells = max(0, min(width, int(round((win.used_pct / 100.0) * width))))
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

    near_cap = win.used_pct >= 85.0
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


def _format_status_col(analysis: PaceAnalysis) -> str:
    """Format fixed-width 14-char projection + utilization badge."""
    if analysis.state == "unused":
        return f"{ANSI_BOLD}{ANSI_BRIGHT_CYAN}{'UNUSED!':<14}{ANSI_RESET}"
    if analysis.state == "early":
        return f"{ANSI_DIM}{'early':<14}{ANSI_RESET}"
    if analysis.est_pct is None:
        return f"{ANSI_DIM}{'-':<14}{ANSI_RESET}"

    est_str = f"est {min(analysis.est_pct, 9999.0):3.0f}%"
    if analysis.state == "cap":
        return f"{ANSI_BOLD}{ANSI_BRIGHT_RED}{est_str:<9} CAP!{ANSI_RESET}"
    if analysis.state == "burn":
        return f"{ANSI_MAGENTA}{est_str:<9} {ANSI_BOLD}USE!{ANSI_RESET}"
    if analysis.state == "pace":
        return f"{ANSI_CYAN}{est_str:<9} pace{ANSI_RESET}"
    return f"{ANSI_YELLOW}{est_str:<9} fast{ANSI_RESET}"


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


def _render_fleet_line(items: list[ProviderQuota], now_ts: float) -> str:
    """Compute combined multi-agent sustainability for continuous subscriptions."""
    p5_vals: list[float] = []
    p7_vals: list[float] = []
    next_refill: tuple[float, str] | None = None

    for item in items:
        if item.error and not item.windows:
            continue
        by_label = {w.label: w for w in item.windows}
        w5 = by_label.get("5h")
        w7 = by_label.get("7d")
        if w5:
            a5 = _analyze_window(w5, now_ts)
            p5_vals.append(_fleet_effective_pace(w5, a5))
        if w7:
            a7 = _analyze_window(w7, now_ts)
            p7_vals.append(_fleet_effective_pace(w7, a7))
            if a7.remaining_secs is not None and w7.used_pct >= 5.0:
                if next_refill is None or a7.remaining_secs < next_refill[0]:
                    next_refill = (a7.remaining_secs, item.name)

    pool_count = max(len(p5_vals), len(p7_vals))
    if pool_count == 0:
        return f" {ANSI_DIM}FLEET: waiting for quota data{ANSI_RESET}"

    # 5h combined fleet utilization
    if p5_vals:
        f5_pct = (sum(p5_vals) / len(p5_vals)) * 100.0
        if f5_pct <= 85.0:
            s5 = f"{ANSI_BRIGHT_GREEN}{f5_pct:3.0f}% ∞{ANSI_RESET}"
        elif f5_pct <= 105.0:
            s5 = f"{ANSI_BRIGHT_CYAN}{f5_pct:3.0f}% ≈cap{ANSI_RESET}"
        else:
            s5 = f"{ANSI_BRIGHT_YELLOW}{f5_pct:3.0f}% fast{ANSI_RESET}"
    else:
        s5 = f"{ANSI_DIM}n/a{ANSI_RESET}"

    # 7d continuous-subscription sustainability
    if p7_vals:
        f7_ratio = sum(p7_vals) / len(p7_vals)
        f7_pct = f7_ratio * 100.0
        if f7_ratio <= 0.01:
            s7 = f"{ANSI_BRIGHT_GREEN}  0% ∞ (idle!){ANSI_RESET}"
        elif f7_ratio <= 0.85:
            headroom_x = 1.0 / f7_ratio
            s7 = f"{ANSI_BRIGHT_GREEN}{f7_pct:3.0f}% ∞ (can {headroom_x:.1f}x){ANSI_RESET}"
        elif f7_ratio <= 1.05:
            s7 = f"{ANSI_BRIGHT_CYAN}{f7_pct:3.0f}% ∞ (optimal){ANSI_RESET}"
        else:
            days_last = 7.0 / f7_ratio
            color = ANSI_BRIGHT_RED if f7_ratio >= 1.4 else ANSI_BRIGHT_YELLOW
            s7 = f"{color}{f7_pct:3.0f}% (~{days_last:.1f}d/wk){ANSI_RESET}"
    else:
        s7 = f"{ANSI_DIM}n/a{ANSI_RESET}"

    refill_part = ""
    if next_refill is not None:
        refill_part = f" {ANSI_DIM}|{ANSI_RESET} refill: {ANSI_CYAN}{next_refill[1]}{ANSI_RESET} {_format_duration(next_refill[0])}"

    return (
        f" {ANSI_BOLD}{ANSI_WHITE}FLEET({pool_count}){ANSI_RESET}  "
        f"5h {s5} {ANSI_DIM}|{ANSI_RESET} 7d {s7}{refill_part}"
    )


def _pick_use_next(items: list[ProviderQuota], now_ts: float) -> str:
    """Recommend which AI subscriptions to burn next so weekly quotas never go to waste."""
    scored: list[tuple[float, str]] = []

    for item in items:
        if item.error and not item.windows:
            continue
        by_label = {w.label: w for w in item.windows}
        w5 = by_label.get("5h")
        w7 = by_label.get("7d")

        if (w5 and w5.used_pct >= 85.0) or (w7 and w7.used_pct >= 90.0):
            continue

        a5 = _analyze_window(w5, now_ts) if w5 else None
        a7 = _analyze_window(w7, now_ts) if w7 else None

        score = 0.0
        reasons: list[str] = []

        # 1. Completely untouched weekly quota -> highest priority to open & use.
        if w7 and a7 and a7.state == "unused":
            score += 95.0
            reasons.append("7d 100% unused")
        elif w7 and a7:
            left7 = 100.0 - w7.used_pct
            score += left7 * 0.7
            if a7.remaining_secs is not None and a7.remaining_secs < 48 * 3600 and left7 >= 25.0:
                score += 45.0
                reasons.append(f"7d {left7:.0f}% left, {_format_duration(a7.remaining_secs)}!")
            elif a7.state == "burn" and a7.est_pct is not None:
                score += (100.0 - a7.est_pct) * 0.5
                reasons.append(f"7d est {a7.est_pct:.0f}%")

        # 2. Expiring 5h window with large unused surplus -> burn before reset wipes it.
        if w5 and a5 and a5.remaining_secs is not None:
            left5 = 100.0 - w5.used_pct
            if a5.remaining_secs <= 2.5 * 3600 and left5 >= 50.0:
                score += 55.0 + left5 * 0.3
                reasons.append(f"5h {left5:.0f}% left, {_format_duration(a5.remaining_secs)}!")
            elif a5.state == "burn" and a5.est_pct is not None:
                score += 20.0
                if not reasons:
                    reasons.append(f"5h est {a5.est_pct:.0f}%")
        elif w5 and a5 and a5.state == "unused" and not reasons:
            score += 30.0
            reasons.append("5h unused")

        if not reasons and w7:
            reasons.append(f"7d {100.0 - w7.used_pct:.0f}% left")

        label = item.name
        summary = f"{label} ({reasons[0]})" if reasons else label
        scored.append((score, summary))

    if not scored:
        return "All active agents near cap — pause or wait for next reset"

    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = [text for _, text in scored[:2]]
    return " · ".join(top)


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


def _character_stage_context(
    agent_key: str,
    items: list[ProviderQuota],
    now_ts: float,
) -> tuple[str, str, str, str]:
    """Return `(mood, headline, speech, detail)` driven by live quota for `agent_key`."""
    match = next((it for it in items if _provider_to_agent_key(it.name) == agent_key), None)
    if match is None or (match.error and not match.windows):
        return (
            "idle",
            "Status: Standby",
            "Waiting for live quota data. Press [R] to refresh!",
            match.error if match and match.error else "no quota yet",
        )

    by_label = {w.label: w for w in match.windows}
    w5 = by_label.get("5h")
    w7 = by_label.get("7d")
    a5 = _analyze_window(w5, now_ts) if w5 else None
    a7 = _analyze_window(w7, now_ts) if w7 else None

    u5 = w5.used_pct if w5 else 0.0
    u7 = w7.used_pct if w7 else 0.0
    r5 = _format_duration(a5.remaining_secs) if a5 and a5.remaining_secs is not None else "idle"
    r7 = _format_duration(a7.remaining_secs) if a7 and a7.remaining_secs is not None else "idle"
    detail = f"5h {u5:.0f}% ({r5}) · 7d {u7:.0f}% ({r7})"

    if u5 >= 85.0 or u7 >= 90.0:
        return (
            "cap",
            "Mood: Near Cap!",
            "Almost at the ceiling! Let me rest and switch to another girl for now.",
            detail,
        )
    if a5 and a5.state == "burn":
        return (
            "use",
            "Mood: Waiting for You (USE!)",
            f"5h still has {100.0 - u5:.0f}% left and resets in {r5} — come use me!",
            detail,
        )
    if (a7 and a7.state == "fast") or (a5 and a5.state == "fast"):
        return (
            "fast",
            "Mood: Full Throttle!",
            "We are burning nicely! Weekly subscription is getting full value.",
            detail,
        )
    return (
        "idle",
        "Mood: Smooth Cruise",
        "Right on target pace. Plenty of room to keep building together!",
        detail,
    )


def render_report(
    items: list[ProviderQuota],
    *,
    status_note: str | None = None,
    interactive: bool = False,
    sprites: dict[str, sprite_stage.LoadedSprite] | None = None,
    active_agent: str = "gemini",
    frame_index: int = 0,
    graphics_mode: str = "halfblock",
    pixel_scale: int | None = None,
) -> tuple[str, str | None, int]:
    """Render the HUD string plus optional Sixel/Kitty overlay and its 1-based stage start row."""
    now_ts = time.time()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    width = 84

    legend = (
        f"{ANSI_GREEN}█{ANSI_RESET}{ANSI_DIM} now  "
        f"{ANSI_BOLD}{ANSI_WHITE}│{ANSI_RESET}{ANSI_DIM} pace  "
        f"{ANSI_MAGENTA}▒◆{ANSI_RESET}{ANSI_DIM}/{ANSI_BRIGHT_YELLOW}»{ANSI_RESET}{ANSI_DIM} est{ANSI_RESET}"
    )
    lines: list[str] = [
        f"{ANSI_BOLD}{ANSI_CYAN} QUOTAHUD{ANSI_RESET}      {ANSI_DIM}{now_str}{ANSI_RESET}    {legend}",
        f"{ANSI_DIM}{'─' * width}{ANSI_RESET}",
    ]

    for group_idx, item in enumerate(items):
        if group_idx > 0:
            lines.append("")
        plan_suffix = f" ({item.plan})" if item.plan else ""
        header_label = f"{item.name}{plan_suffix}"
        age_str = _format_age(item.updated_at, now_ts)
        meta = item.source if not age_str or item.source == "live" else f"{item.source}·{age_str}"

        if item.error and not item.windows:
            lines.append(
                f" {ANSI_BOLD}{header_label:<12}{ANSI_RESET} {ANSI_YELLOW}{item.error[:64]}{ANSI_RESET}"
            )
            continue

        for idx, win in enumerate(item.windows):
            analysis = _analyze_window(win, now_ts)
            name_col = f"{ANSI_BOLD}{header_label:<12}{ANSI_RESET}" if idx == 0 else " " * 12
            bar = _render_hud_bar(win, analysis, width=20)
            pct_color = (
                ANSI_BRIGHT_RED
                if win.used_pct >= 85.0
                else (ANSI_BRIGHT_YELLOW if analysis.state == "fast" else ANSI_GREEN)
            )
            status_col = _format_status_col(analysis)

            if analysis.remaining_secs is None:
                reset_str = f"{ANSI_DIM}{'idle':<6}{ANSI_RESET}"
            elif analysis.remaining_secs <= 0:
                reset_str = f"{ANSI_BRIGHT_GREEN}{'now':<6}{ANSI_RESET}"
            else:
                reset_str = f"{ANSI_DIM}{_format_duration(analysis.remaining_secs):<6}{ANSI_RESET}"

            meta_col = f" {ANSI_DIM}({meta}){ANSI_RESET}" if idx == 0 and meta else ""
            lines.append(
                f" {name_col} {win.label:<2} [{bar}] {pct_color}{win.used_pct:5.1f}%{ANSI_RESET}  "
                f"{status_col} {reset_str}{meta_col}"
            )

    lines.append(f"{ANSI_DIM}{'─' * width}{ANSI_RESET}")
    if items:
        lines.append(_render_fleet_line(items, now_ts))
        rec = _pick_use_next(items, now_ts)
        lines.append(f" {ANSI_BOLD}{ANSI_BRIGHT_GREEN}>> USE NEXT:{ANSI_RESET} {rec[:68]}")
    else:
        lines.append(f" {ANSI_DIM}No cached quota yet — press [R] to query agy / codex / claude.{ANSI_RESET}")
        lines.append("")
    if status_note:
        lines.append(f" {ANSI_CYAN}{status_note}{ANSI_RESET}")
    elif interactive:
        drag_hint = f"   {ANSI_BOLD}[Drag]{ANSI_RESET} Move" if os.name == "nt" else ""
        lines.append(
            f" {ANSI_BOLD}[R]{ANSI_RESET} Refresh   {ANSI_BOLD}[G]{ANSI_RESET} Graphics   "
            f"{ANSI_BOLD}[+/-]{ANSI_RESET} Scale{drag_hint}   {ANSI_BOLD}[Q]{ANSI_RESET} Quit"
        )

    graphic_payload: str | None = None
    stage_start_row = len(lines) + 2  # 1-based row immediately below stage divider
    if sprites is not None:
        lines.append(f"{ANSI_DIM}{'─' * width}{ANSI_RESET}")
        stage_start_row = len(lines) + 1
        mood, headline, speech, detail = _character_stage_context(active_agent, items, now_ts)
        stage_lines, graphic_payload = sprite_stage.render_stage_lines(
            active_key=active_agent,
            sprites=sprites,
            frame_index=frame_index,
            mood=mood,
            headline=headline,
            speech=speech,
            detail=detail,
            graphics_mode=graphics_mode,
            pixel_scale=pixel_scale,
        )
        lines.extend(stage_lines)

    return "\n".join(lines), graphic_payload, stage_start_row


def _poll_key(timeout: float = 0.25) -> str | None:
    """Non-blocking single keypress reader across Windows and Linux (ignores VT mouse bursts)."""
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    return None
                # Ignore VT mouse/escape sequences (e.g. \x1b[M... or \x1b[<...M) while preserving bare Esc.
                if ch == "\x1b":
                    time.sleep(0.005)
                    if msvcrt.kbhit():
                        while msvcrt.kbhit():
                            msvcrt.getwch()
                        return None
                return ch
            time.sleep(0.03)
        return None

    import select

    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    if not ready:
        return None
    return sys.stdin.read(1)


def run_tui(*, timeout: float = 15.0, graphics_pref: str = "auto") -> int:
    """Run minimal alternate-screen interactive TUI with 2s sprite polling and Sixel/Kitty stage."""
    items: list[ProviderQuota] = []
    sprites = sprite_stage.load_all_sprites(SPRITES_DIR)
    last_dir_sig = sprite_stage.sprites_dir_signature(SPRITES_DIR)
    active_agent = "gemini"
    frame_index = 0
    detected_mode = sprite_stage.detect_graphics_mode(graphics_pref)
    graphics_mode = detected_mode
    native_graphic = detected_mode if detected_mode in ("sixel", "kitty") else "sixel"
    pixel_scale: int | None = None  # None = auto-fit per frame
    last_graphic_sig: tuple[Any, ...] | None = None
    refresh_gen = 0
    win_helper = _WindowsBorderlessHelper(WINDOW_TITLE)

    def _current_scale() -> int:
        if pixel_scale is not None:
            return pixel_scale
        sp = sprites.get(active_agent)
        if not sp:
            return 4
        _fn, fw, fh, _pos, _tot = sp.frame_info("idle", frame_index)
        return sprite_stage.default_pixel_scale(fw or sp.width, fh or sp.height)

    def _draw(note: str | None = None, *, force_full: bool = False) -> None:
        nonlocal last_graphic_sig
        eff_scale = _current_scale()
        rendered, graphic_payload, stage_start_row = render_report(
            items,
            status_note=note,
            interactive=True,
            sprites=sprites,
            active_agent=active_agent,
            frame_index=frame_index,
            graphics_mode=graphics_mode,
            pixel_scale=eff_scale,
        )
        all_lines = rendered.splitlines()

        sp = sprites.get(active_agent)
        fname, _fw, _fh, f_pos, _tot = sp.frame_info("idle", frame_index) if sp and sp.has_frames else ("", 0, 0, 0, 0)
        graphic_sig = (active_agent, fname, f_pos, graphics_mode, eff_scale, refresh_gen, note)

        # When a Sixel/Kitty image is already on screen and unchanged, update only
        # the upper HUD rows so the image below never flickers on 1-second clock ticks.
        if (
            not force_full
            and graphic_payload is not None
            and last_graphic_sig == graphic_sig
            and stage_start_row > 1
        ):
            hud_only = "\n".join(f"{line}\x1b[K" for line in all_lines[: stage_start_row - 1])
            sys.stdout.write(f"\x1b[H{hud_only}")
            sys.stdout.flush()
            return

        clear_kitty = "\x1b_Ga=d,d=A,q=2;\x1b\\" if detected_mode == "kitty" else ""
        framed = "\n".join(f"{line}\x1b[K" for line in all_lines)
        buf = f"{clear_kitty}\x1b[H{framed}\x1b[J"
        if graphic_payload is not None:
            buf += f"\x1b[{stage_start_row + 1};4H{graphic_payload}\x1b[H"
        sys.stdout.write(buf)
        sys.stdout.flush()
        last_graphic_sig = graphic_sig

    old_termios = None
    if os.name != "nt" and sys.stdin.isatty():
        import termios
        import tty

        old_termios = termios.tcgetattr(sys.stdin.fileno())
        tty.setcbreak(sys.stdin.fileno())

    try:
        mouse_on = "\x1b[?1000h" if os.name == "nt" else ""
        sys.stdout.write(f"\x1b]0;{WINDOW_TITLE}\x07\x1b[?1049h\x1b[?25l{mouse_on}")
        sys.stdout.flush()
        win_helper.start()

        items = _load_last_snapshot()
        _draw(force_full=True)
        last_clock_at = time.monotonic()
        last_sprite_poll_at = last_clock_at

        while True:
            active_sprite = sprites.get(active_agent)
            frames = active_sprite.frames_for("idle") if active_sprite else []
            fps = active_sprite.fps if active_sprite and active_sprite.fps > 0 else sprite_stage.DEFAULT_SLIDESHOW_FPS
            poll_interval = max(0.08, 1.0 / fps)

            key = _poll_key(0.1)
            if key is not None:
                lower = key.lower()
                if lower in ("q", "\x1b", "\x03"):
                    break
                if lower == "r":
                    _draw("Refreshing quotas...", force_full=True)
                    sprites = sprite_stage.load_all_sprites(SPRITES_DIR)
                    last_dir_sig = sprite_stage.sprites_dir_signature(SPRITES_DIR)
                    items = fetch_all(timeout=timeout)
                    refresh_gen += 1
                    _draw(force_full=True)
                    last_clock_at = time.monotonic()
                    last_sprite_poll_at = last_clock_at
                    continue
                if lower == "g":
                    graphics_mode = "halfblock" if graphics_mode in ("sixel", "kitty") else native_graphic
                    _draw(force_full=True)
                    last_clock_at = time.monotonic()
                    continue
                if lower in ("n", " "):
                    if frames:
                        frame_index = (frame_index + 1) % len(frames)
                    _draw(force_full=True)
                    last_sprite_poll_at = time.monotonic()
                    continue
                if key in ("+", "="):
                    pixel_scale = min(sprite_stage.MAX_PIXEL_SCALE, _current_scale() + 1)
                    _draw(force_full=True)
                    continue
                if key in ("-", "_"):
                    pixel_scale = max(sprite_stage.MIN_PIXEL_SCALE, _current_scale() - 1)
                    _draw(force_full=True)
                    continue
                if lower in ("1", "2", "3"):
                    active_agent = sprite_stage.AGENT_ORDER[int(lower) - 1]
                    frame_index = 0
                    pixel_scale = None
                    _draw(force_full=True)
                    last_sprite_poll_at = time.monotonic()
                    continue
                if key == "\t":
                    idx = (sprite_stage.AGENT_ORDER.index(active_agent) + 1) % len(sprite_stage.AGENT_ORDER)
                    active_agent = sprite_stage.AGENT_ORDER[idx]
                    frame_index = 0
                    pixel_scale = None
                    _draw(force_full=True)
                    last_sprite_poll_at = time.monotonic()
                    continue

            now_m = time.monotonic()
            # Every 2s (or configured sprite interval): hot-poll sprites/ directory & advance image.
            if now_m - last_sprite_poll_at >= poll_interval:
                new_dir_sig = sprite_stage.sprites_dir_signature(SPRITES_DIR)
                dir_changed = new_dir_sig != last_dir_sig
                if dir_changed:
                    sprites = sprite_stage.load_all_sprites(SPRITES_DIR)
                    last_dir_sig = new_dir_sig
                    refresh_gen += 1
                    active_sprite = sprites.get(active_agent)
                    frames = active_sprite.frames_for("idle") if active_sprite else []
                if len(frames) > 1:
                    frame_index = (frame_index + 1) % len(frames)
                _draw(force_full=dir_changed or len(frames) > 1)
                last_sprite_poll_at = now_m
                last_clock_at = now_m
            elif now_m - last_clock_at >= 1.0:
                _draw(force_full=False)
                last_clock_at = now_m
    except KeyboardInterrupt:
        pass
    finally:
        win_helper.stop()
        if old_termios is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_termios)
        mouse_off = "\x1b[?1000l" if os.name == "nt" else ""
        sys.stdout.write(f"{mouse_off}\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    return 0


def main() -> int:
    """CLI entry point supporting one-shot output, JSON export, and interactive TUI."""
    _enable_windows_ansi()
    parser = argparse.ArgumentParser(description="Check 5h/7d quota usage for agy, codex, and claude.")
    parser.add_argument("--tui", "-i", action="store_true", help="launch interactive single-key TUI")
    parser.add_argument(
        "--graphics",
        choices=("auto", "sixel", "kitty", "halfblock"),
        default="auto",
        help="sprite rendering backend (default: auto)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print normalized JSON and exit")
    parser.add_argument("--timeout", type=float, default=15.0, help="per-provider probe timeout in seconds")
    args = parser.parse_args()

    if args.tui:
        return run_tui(timeout=args.timeout, graphics_pref=args.graphics)

    items = fetch_all(timeout=args.timeout)
    if args.as_json:
        print(json.dumps([asdict(item) for item in items], indent=2))
        return 0

    rendered, _payload, _row = render_report(items, interactive=False)
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
