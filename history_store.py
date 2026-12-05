"""Permanent append-only JSONL usage ledger, read-only local token sync, and HTML chart generator.

Zero third-party dependencies (Python 3.11+ standard library only).
All persistent files live strictly inside `<script_dir>/data/` (never in `~/`):
- `data/quota_snapshots.jsonl` — append-only quota % snapshots (never auto-cleaned)
- `data/token_events.jsonl`    — append-only deduplicated per-turn token events (never auto-cleaned)
- `data/ingest_state.json`     — incremental scan cursor (`file -> mtime_ns`) for fast re-sync

Safety guarantee:
- Token ingestion is 100% offline read-only over local session JSONLs already written by
  Antigravity (`agy`), Codex (`codex`), and Claude Code (`claude`).
- Zero network requests, zero credential reads, zero mutation of CLI session directories.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

import i18n

AGENTS = ("Gemini", "Codex", "Claude")
ACTIVE_SESSION_GAP_SECS = 15 * 60  # gaps > 15m are idle time, excluded from active tok/min
ACTIVE_TURN_FLOOR_SECS = 30.0      # baseline duration credit per isolated burst/turn

AGENT_COLORS: dict[str, str] = {
    "Gemini": "#a855f7",
    "Codex": "#38bdf8",
    "Claude": "#f59e0b",
}


# Conservative reference API rates in USD per 1,000,000 tokens:
# (input, cache_write, cache_read, output). Users may override via `data/pricing.json`.
DEFAULT_MODEL_RATES: list[tuple[str, tuple[float, float, float, float]]] = [
    ("claude-opus", (5.0, 6.25, 0.50, 25.0)),
    ("claude-sonnet", (3.0, 3.75, 0.30, 15.0)),
    ("claude-haiku", (0.80, 1.00, 0.08, 4.0)),
    ("hydrogen", (2.0, 2.0, 0.20, 12.0)),
    ("gemini-pro", (2.0, 2.0, 0.20, 12.0)),
    ("neon", (1.25, 1.25, 0.125, 10.0)),
    ("flash", (0.30, 0.30, 0.03, 2.50)),
    ("astra", (5.0, 5.0, 0.50, 20.0)),
    ("luna", (0.50, 0.50, 0.05, 2.0)),
    ("mini", (0.50, 0.50, 0.05, 2.0)),
    ("gpt-", (2.0, 2.0, 0.20, 8.0)),
]

DEFAULT_AGENT_RATES: dict[str, tuple[float, float, float, float]] = {
    "Gemini": (1.25, 1.25, 0.125, 10.0),
    "Codex": (2.0, 2.0, 0.20, 8.0),
    "Claude": (3.0, 3.75, 0.30, 15.0),
}


def pricing_path(data_dir: Path) -> Path:
    """Return optional user pricing override path (`data/pricing.json`)."""
    return data_dir / "pricing.json"


def load_custom_rates(data_dir: Path) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Load optional per-model USD/1M overrides from `data/pricing.json`."""
    path = pricing_path(data_dir)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return []
        overrides: list[tuple[str, tuple[float, float, float, float]]] = []
        for pattern, cfg in raw.items():
            if not isinstance(cfg, dict):
                continue
            r_in = float(cfg.get("input", 0.0))
            r_cw = float(cfg.get("cache_write", r_in))
            r_cr = float(cfg.get("cache_read", r_in * 0.1))
            r_out = float(cfg.get("output", 0.0))
            overrides.append((str(pattern).lower(), (r_in, r_cw, r_cr, r_out)))
        return overrides
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return []


def resolve_rate(
    agent: str,
    model: str,
    custom_rates: list[tuple[str, tuple[float, float, float, float]]] | None = None,
) -> tuple[float, float, float, float]:
    """Resolve `(input, cache_write, cache_read, output)` USD/1M rate for `(agent, model)`."""
    m_low = (model or "").lower()
    for pat, rates in (custom_rates or ()):
        if pat in m_low:
            return rates
    for pat, rates in DEFAULT_MODEL_RATES:
        if pat in m_low:
            return rates
    return DEFAULT_AGENT_RATES.get(agent, (2.0, 2.0, 0.20, 8.0))


def estimate_event_usd(
    ev: dict[str, Any],
    custom_rates: list[tuple[str, tuple[float, float, float, float]]] | None = None,
) -> float:
    """Estimate equivalent public API USD value for one normalized token event."""
    r_in, r_cw, r_cr, r_out = resolve_rate(
        str(ev.get("agent") or ""),
        str(ev.get("model") or ""),
        custom_rates,
    )
    inp = int(ev.get("input_tokens") or 0)
    cw = int(ev.get("cache_write_tokens") or 0)
    cr = int(ev.get("cache_read_tokens") or 0)
    out = int(ev.get("output_tokens") or 0)
    return (inp * r_in + cw * r_cw + cr * r_cr + out * r_out) / 1_000_000.0


def format_usd(amount: float) -> str:
    """Format estimated USD compactly (e.g. ~$1,240, ~$42.80, ~$0.35)."""
    if amount >= 1000.0:
        return f"~${amount:,.0f}"
    if amount >= 100.0:
        return f"~${amount:.1f}"
    return f"~${amount:.2f}"


def quota_log_path(data_dir: Path) -> Path:
    """Return path to the permanent append-only quota snapshots JSONL."""
    return data_dir / "quota_snapshots.jsonl"


def token_log_path(data_dir: Path) -> Path:
    """Return path to the permanent append-only token events JSONL."""
    return data_dir / "token_events.jsonl"


def ingest_state_path(data_dir: Path) -> Path:
    """Return path to the incremental file-mtime cursor JSON."""
    return data_dir / "ingest_state.json"


def _iso_from_ts(ts: float) -> str:
    """Format UNIX epoch float as UTC ISO-8601 string."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _parse_iso(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp string into a UNIX epoch float."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _local_date_hour(ts: float) -> tuple[str, int]:
    """Return local `(YYYY-MM-DD, hour_0_23)` for a UNIX timestamp."""
    dt = datetime.fromtimestamp(ts).astimezone()
    return dt.strftime("%Y-%m-%d"), dt.hour


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON without leaving truncated files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f"{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> int:
    """Append JSON lines permanently to `path` (never truncates or auto-cleans)."""
    if not records:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(records)


def append_quota_snapshots(data_dir: Path, items: list[Any], *, now_ts: float | None = None) -> int:
    """Append one permanent snapshot record per valid agent to `data/quota_snapshots.jsonl`."""
    ts = time.time() if now_ts is None else float(now_ts)
    iso = _iso_from_ts(ts)
    local_date, local_hour = _local_date_hour(ts)
    records: list[dict[str, Any]] = []

    for item in items:
        if getattr(item, "error", None) and not getattr(item, "windows", None):
            continue
        by_label = {w.label: w for w in getattr(item, "windows", [])}
        w5 = by_label.get("5h")
        w7 = by_label.get("7d")
        if w5 is None and w7 is None:
            continue
        records.append(
            {
                "ts": round(ts, 3),
                "iso": iso,
                "date": local_date,
                "hour": local_hour,
                "agent": str(getattr(item, "name", "")),
                "source": str(getattr(item, "source", "")),
                "used_5h": round(w5.used_pct, 2) if w5 is not None else None,
                "resets_5h": w5.resets_at if w5 is not None else None,
                "used_7d": round(w7.used_pct, 2) if w7 is not None else None,
                "resets_7d": w7.resets_at if w7 is not None else None,
            }
        )
    return _append_jsonl(quota_log_path(data_dir), records)


def _load_known_token_keys(data_dir: Path) -> set[str]:
    """Load existing event keys from `data/token_events.jsonl` to guarantee zero duplicates."""
    path = token_log_path(data_dir)
    if not path.exists():
        return set()
    keys: set[str] = set()
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = rec.get("key")
                if isinstance(key, str):
                    keys.add(key)
    except OSError:
        pass
    return keys


def _load_ingest_mtimes(data_dir: Path) -> dict[str, int]:
    """Load `file_path -> mtime_ns` cursor for incremental scanning."""
    path = ingest_state_path(data_dir)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data.get("files") if isinstance(data, dict) else None
        if isinstance(files, dict):
            return {str(k): int(v) for k, v in files.items() if isinstance(v, int)}
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}


def _make_token_record(
    *,
    key: str,
    ts: float,
    agent: str,
    model: str,
    input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
) -> dict[str, Any]:
    """Build a normalized token event record."""
    inp = max(0, int(input_tokens))
    cread = max(0, int(cache_read_tokens))
    cwrite = max(0, int(cache_write_tokens))
    out = max(0, int(output_tokens))
    reas = max(0, int(reasoning_tokens))
    non_cache = inp + cwrite + out
    total = non_cache + cread
    local_date, local_hour = _local_date_hour(ts)
    return {
        "key": key,
        "ts": round(ts, 3),
        "iso": _iso_from_ts(ts),
        "date": local_date,
        "hour": local_hour,
        "agent": agent,
        "model": model or "unknown",
        "input_tokens": inp,
        "cache_read_tokens": cread,
        "cache_write_tokens": cwrite,
        "output_tokens": out,
        "reasoning_tokens": reas,
        "non_cache_tokens": non_cache,
        "total_tokens": total,
    }


def _scan_claude_file(path: Path) -> list[dict[str, Any]]:
    """Parse one Claude Code session JSONL, deduplicating streaming chunks by `message.id`."""
    by_msg_id: dict[str, dict[str, Any]] = {}
    fallback_seq = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for line in lines:
        if "input_tokens" not in line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        ts = _parse_iso(entry.get("timestamp"))
        if ts is None:
            continue

        msg_id = msg.get("id") or entry.get("uuid")
        if not isinstance(msg_id, str) or not msg_id:
            fallback_seq += 1
            msg_id = f"{path.stem}:{fallback_seq}"
        key = f"claude:{msg_id}"

        details = usage.get("output_tokens_details") or {}
        rec = _make_token_record(
            key=key,
            ts=ts,
            agent="Claude",
            model=str(msg.get("model") or "claude"),
            input_tokens=int(usage.get("input_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            reasoning_tokens=int(details.get("thinking_tokens") or 0) if isinstance(details, dict) else 0,
        )
        if rec["total_tokens"] <= 0:
            continue
        prev = by_msg_id.get(key)
        # Keep the final/largest usage snapshot for the same streaming message id.
        if prev is None or (rec["output_tokens"], rec["total_tokens"], rec["ts"]) >= (
            prev["output_tokens"],
            prev["total_tokens"],
            prev["ts"],
        ):
            by_msg_id[key] = rec

    return list(by_msg_id.values())


def _scan_codex_file(path: Path) -> list[dict[str, Any]]:
    """Parse one Codex session JSONL, deduplicating repeated cumulative `token_count` events."""
    records: list[dict[str, Any]] = []
    seen_totals: set[tuple[int, int, int]] = set()
    current_model = "codex"
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for line in lines:
        if "token_count" not in line and '"model"' not in line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue

        if isinstance(payload.get("model"), str) and payload["model"]:
            current_model = payload["model"]

        if payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        last_u = info.get("last_token_usage")
        tot_u = info.get("total_token_usage")
        if not isinstance(last_u, dict) or not isinstance(tot_u, dict):
            continue

        tot_sig = (
            int(tot_u.get("total_tokens") or 0),
            int(tot_u.get("input_tokens") or 0),
            int(tot_u.get("output_tokens") or 0),
        )
        if tot_sig[0] <= 0 or tot_sig in seen_totals:
            continue
        seen_totals.add(tot_sig)

        ts = _parse_iso(entry.get("timestamp"))
        if ts is None:
            continue

        # Codex's `input_tokens` includes `cached_input_tokens`; split cleanly into non-cached + cached.
        raw_in = int(last_u.get("input_tokens") or 0)
        cached_in = int(last_u.get("cached_input_tokens") or 0)
        uncached_in = max(0, raw_in - cached_in)
        cwrite = int(last_u.get("cache_write_input_tokens") or 0)
        out = int(last_u.get("output_tokens") or 0)
        reas = int(last_u.get("reasoning_output_tokens") or 0)

        key = f"codex:{path.stem}:{tot_sig[0]}:{tot_sig[1]}:{tot_sig[2]}"
        rec = _make_token_record(
            key=key,
            ts=ts,
            agent="Codex",
            model=current_model,
            input_tokens=uncached_in,
            cache_read_tokens=cached_in,
            cache_write_tokens=cwrite,
            output_tokens=out,
            reasoning_tokens=reas,
        )
        if rec["total_tokens"] > 0:
            records.append(rec)

    return records


def _scan_gemini_file(path: Path) -> list[dict[str, Any]]:
    """Parse one Antigravity (`agy`) transcript.jsonl (`PLANNER_RESPONSE` rows)."""
    records: list[dict[str, Any]] = []
    # Path shape: .../.gemini/antigravity-cli/brain/<conv_id>/.system_generated/logs/transcript.jsonl
    conv_id = path.parent.parent.parent.name if len(path.parents) >= 3 else path.stem
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for line in lines:
        if "PLANNER_RESPONSE" not in line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "PLANNER_RESPONSE":
            continue
        ts = _parse_iso(entry.get("created_at"))
        if ts is None:
            continue
        step_idx = entry.get("step_index")
        if step_idx is None:
            continue

        model = str(entry.get("model") or "gemini")
        # Skip 3P Claude/GPT turns inside AGY so Gemini stats stay pure to the Gemini pool.
        if any(tok in model.lower() for tok in ("claude", "gpt", "o1", "o3")):
            continue

        key = f"gemini:{conv_id}:{step_idx}"
        rec = _make_token_record(
            key=key,
            ts=ts,
            agent="Gemini",
            model=model,
            input_tokens=int(entry.get("input_tokens") or 0),
            cache_read_tokens=int(entry.get("cache_read_tokens") or 0),
            cache_write_tokens=0,
            output_tokens=int(entry.get("output_tokens") or 0),
            reasoning_tokens=int(entry.get("thinking_tokens") or 0),
        )
        if rec["total_tokens"] > 0:
            records.append(rec)

    return records


def sync_token_history(
    data_dir: Path,
    *,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    agy_brain_dir: Path | None = None,
) -> dict[str, int]:
    """Incrementally ingest local read-only CLI session logs into `data/token_events.jsonl`.

    Never deletes or modifies source CLI logs and never auto-cleans `token_events.jsonl`.
    Returns a count of newly appended events per agent.
    """
    home = Path.home()
    c_root = claude_dir if claude_dir is not None else (home / ".claude" / "projects")
    x_root = codex_dir if codex_dir is not None else (home / ".codex" / "sessions")
    a_root = agy_brain_dir if agy_brain_dir is not None else (home / ".gemini" / "antigravity-cli" / "brain")

    known_keys = _load_known_token_keys(data_dir)
    known_mtimes = _load_ingest_mtimes(data_dir)
    updated_mtimes = dict(known_mtimes)

    new_records: list[dict[str, Any]] = []
    added_counts: dict[str, int] = {a: 0 for a in AGENTS}

    sources: list[tuple[str, list[Path], Any]] = []
    if c_root.is_dir():
        sources.append(("Claude", sorted(c_root.rglob("*.jsonl")), _scan_claude_file))
    if x_root.is_dir():
        sources.append(("Codex", sorted(x_root.rglob("*.jsonl")), _scan_codex_file))
    if a_root.is_dir():
        agy_files: list[Path] = []
        try:
            for conv_dir in a_root.iterdir():
                cand = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                if cand.is_file():
                    agy_files.append(cand)
        except OSError:
            pass
        sources.append(("Gemini", sorted(agy_files), _scan_gemini_file))

    for agent, files, scanner in sources:
        for fpath in files:
            try:
                mtime_ns = fpath.stat().st_mtime_ns
            except OSError:
                continue
            fkey = str(fpath)
            if known_mtimes.get(fkey) == mtime_ns:
                continue
            for rec in scanner(fpath):
                if rec["key"] not in known_keys:
                    known_keys.add(rec["key"])
                    new_records.append(rec)
                    added_counts[agent] = added_counts.get(agent, 0) + 1
            updated_mtimes[fkey] = mtime_ns

    if new_records:
        new_records.sort(key=lambda r: r["ts"])
        _append_jsonl(token_log_path(data_dir), new_records)

    if updated_mtimes != known_mtimes:
        _atomic_write_json(ingest_state_path(data_dir), {"updated_at": time.time(), "files": updated_mtimes})

    return added_counts


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read all valid JSON objects from a JSONL file."""
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        out.append(rec)
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return out


def compute_active_minutes(timestamps: list[float], *, gap_secs: float = ACTIVE_SESSION_GAP_SECS) -> float:
    """Estimate active working minutes from turn timestamps, excluding idle gaps > `gap_secs`."""
    if not timestamps:
        return 0.0
    ordered = sorted(timestamps)
    active_secs = ACTIVE_TURN_FLOOR_SECS
    for prev, cur in zip(ordered, ordered[1:]):
        dt = cur - prev
        if 0.0 <= dt <= gap_secs:
            active_secs += dt
        elif dt > gap_secs:
            # Start of a new active working burst
            active_secs += ACTIVE_TURN_FLOOR_SECS
    return max(0.5, active_secs / 60.0)


def format_tokens(n: int) -> str:
    """Format token count cleanly (e.g. 12.4M, 348K, 920)."""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def summarize_history(data_dir: Path, *, days: int = 14, now_ts: float | None = None) -> dict[str, Any]:
    """Aggregate permanent token events & quota snapshots for TUI stats and HTML charts."""
    now = time.time() if now_ts is None else float(now_ts)
    today_dt = datetime.fromtimestamp(now).astimezone()
    today_str = today_dt.strftime("%Y-%m-%d")
    day_labels = [(today_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    last_7_set = set(day_labels[-7:])
    day_set = set(day_labels)

    tokens = load_jsonl(token_log_path(data_dir))
    snaps = load_jsonl(quota_log_path(data_dir))
    custom_rates = load_custom_rates(data_dir)

    def _empty_bucket() -> dict[str, Any]:
        return {
            "turns": 0,
            "input": 0,
            "cache_write": 0,
            "cache_read": 0,
            "output": 0,
            "reasoning": 0,
            "non_cache": 0,
            "total": 0,
            "est_usd": 0.0,
        }

    def _add(bucket: dict[str, Any], ev: dict[str, Any], usd: float) -> None:
        bucket["turns"] += 1
        bucket["input"] += int(ev.get("input_tokens") or 0)
        bucket["cache_write"] += int(ev.get("cache_write_tokens") or 0)
        bucket["cache_read"] += int(ev.get("cache_read_tokens") or 0)
        bucket["output"] += int(ev.get("output_tokens") or 0)
        bucket["reasoning"] += int(ev.get("reasoning_tokens") or 0)
        bucket["non_cache"] += int(ev.get("non_cache_tokens") or 0)
        bucket["total"] += int(ev.get("total_tokens") or 0)
        bucket["est_usd"] += usd

    by_agent_today = {a: _empty_bucket() for a in AGENTS}
    by_agent_7d = {a: _empty_bucket() for a in AGENTS}
    by_agent_all = {a: _empty_bucket() for a in AGENTS}
    daily_non_cache: dict[str, dict[str, int]] = {d: {a: 0 for a in AGENTS} for d in day_labels}
    daily_total: dict[str, dict[str, int]] = {d: {a: 0 for a in AGENTS} for d in day_labels}
    hourly_non_cache: list[int] = [0] * 24
    by_model_all: dict[str, dict[str, Any]] = {}
    by_model_7d: dict[str, dict[str, Any]] = {}
    model_timestamps_all: dict[str, list[float]] = defaultdict(list)

    for ev in tokens:
        agent = str(ev.get("agent") or "")
        if agent not in by_agent_all:
            continue
        usd = estimate_event_usd(ev, custom_rates)
        d_str = str(ev.get("date") or "")
        hr = int(ev.get("hour") or 0)
        ts_val = float(ev.get("ts") or 0.0)
        _add(by_agent_all[agent], ev, usd)
        mkey = f"{agent} / {ev.get('model') or 'unknown'}"
        ma = by_model_all.setdefault(mkey, {"agent": agent, "model": str(ev.get("model") or "unknown"), **_empty_bucket()})
        _add(ma, ev, usd)
        if ts_val > 0:
            model_timestamps_all[mkey].append(ts_val)
        if d_str == today_str:
            _add(by_agent_today[agent], ev, usd)
        if d_str in last_7_set:
            _add(by_agent_7d[agent], ev, usd)
            if 0 <= hr < 24:
                hourly_non_cache[hr] += int(ev.get("non_cache_tokens") or 0)
            mb = by_model_7d.setdefault(mkey, {"agent": agent, "model": str(ev.get("model") or "unknown"), **_empty_bucket()})
            _add(mb, ev, usd)
        if d_str in day_set:
            daily_non_cache[d_str][agent] += int(ev.get("non_cache_tokens") or 0)
            daily_total[d_str][agent] += int(ev.get("total_tokens") or 0)

    # Compute 7d quota delta from permanent quota_snapshots.jsonl (handling resets gracefully)
    snaps_by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in snaps:
        ag = str(s.get("agent") or "")
        if ag in AGENTS:
            snaps_by_agent[ag].append(s)

    quota_burn_7d: dict[str, float] = {a: 0.0 for a in AGENTS}
    cutoff_7d = now - 7 * 86400
    for ag, s_list in snaps_by_agent.items():
        recent = sorted((s for s in s_list if float(s.get("ts") or 0) >= cutoff_7d), key=lambda r: float(r.get("ts") or 0))
        prev_u7: float | None = None
        burned = 0.0
        for s in recent:
            u7 = s.get("used_7d")
            if not isinstance(u7, (int, float)):
                continue
            if prev_u7 is not None:
                if u7 >= prev_u7:
                    burned += u7 - prev_u7
                else:
                    # Window reset happened; count usage accumulated in the new window.
                    burned += float(u7)
            prev_u7 = float(u7)
        quota_burn_7d[ag] = round(burned, 1)

    for mkey, ma in by_model_all.items():
        act_mins = compute_active_minutes(model_timestamps_all.get(mkey, []))
        ma["active_mins"] = round(act_mins, 1)
        ma["tok_per_min"] = int(round(ma["non_cache"] / act_mins)) if act_mins > 0 else 0
        ma["out_per_min"] = int(round(ma["output"] / act_mins)) if act_mins > 0 else 0
        ma["total_per_min"] = int(round(ma["total"] / act_mins)) if act_mins > 0 else 0

    top_models_7d = sorted(by_model_7d.values(), key=lambda m: m["est_usd"], reverse=True)[:10]
    top_models_all = sorted(by_model_all.values(), key=lambda m: m["est_usd"], reverse=True)[:12]
    fastest_models_all = sorted(
        (m for m in by_model_all.values() if m["turns"] >= 3),
        key=lambda m: m["tok_per_min"],
        reverse=True,
    )[:10]

    return {
        "generated_at": now,
        "today": today_str,
        "day_labels": day_labels,
        "today_by_agent": by_agent_today,
        "week_by_agent": by_agent_7d,
        "all_by_agent": by_agent_all,
        "daily_non_cache": daily_non_cache,
        "daily_total": daily_total,
        "hourly_non_cache": hourly_non_cache,
        "top_models_7d": top_models_7d,
        "top_models_all": top_models_all,
        "fastest_models_all": fastest_models_all,
        "quota_burn_7d": quota_burn_7d,
        "snapshots_by_agent": dict(snaps_by_agent),
        "total_events": len(tokens),
        "total_snapshots": len(snaps),
    }


def _svg_daily_stacked_bars(
    day_labels: list[str],
    daily: dict[str, dict[str, int]],
    *,
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Build a crisp inline SVG 14-day stacked bar chart per agent."""
    w, h = 860, 250
    pad_l, pad_r, pad_t, pad_b = 58, 18, 18, 36
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    totals = [sum(daily[d].values()) for d in day_labels]
    max_val = max(totals) if any(totals) else 1
    bar_slot = plot_w / max(1, len(day_labels))
    bar_w = max(12.0, bar_slot * 0.64)

    elems: list[str] = [f'<svg viewBox="0 0 {w} {h}" class="chart">']
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = pad_t + plot_h * (1.0 - frac)
        lbl = format_tokens(int(max_val * frac))
        elems.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" stroke="#272c3a" stroke-dasharray="3,3"/>')
        elems.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#8b95a8" font-size="11">{lbl}</text>')

    for idx, day in enumerate(day_labels):
        cx = pad_l + idx * bar_slot + (bar_slot - bar_w) / 2.0
        y_cursor = pad_t + plot_h
        for ag in AGENTS:
            val = daily[day].get(ag, 0)
            if val <= 0:
                continue
            bh = (val / max_val) * plot_h
            y_cursor -= bh
            tip = html.escape(
                i18n.t("report.chart.daily.tip", lang, day=day, agent=ag, tokens=format_tokens(val))
            )
            elems.append(
                f'<rect x="{cx:.1f}" y="{y_cursor:.1f}" width="{bar_w:.1f}" height="{max(1.0, bh):.1f}" '
                f'rx="2" fill="{AGENT_COLORS[ag]}"><title>{tip}</title></rect>'
            )
        short_d = day[5:]
        elems.append(
            f'<text x="{cx + bar_w / 2:.1f}" y="{h - 12}" text-anchor="middle" fill="#8b95a8" font-size="10">{short_d}</text>'
        )

    elems.append("</svg>")
    return "\n".join(elems)


def _svg_quota_lines(
    snaps_by_agent: dict[str, list[dict[str, Any]]],
    *,
    now_ts: float,
    lang: str = i18n.DEFAULT_LANG,
) -> str:
    """Build an inline SVG 7-day quota % trajectory line chart from permanent snapshots."""
    w, h = 860, 220
    pad_l, pad_r, pad_t, pad_b = 46, 18, 16, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    cutoff = now_ts - 7 * 86400
    all_pts = [
        float(s["ts"])
        for s_list in snaps_by_agent.values()
        for s in s_list
        if float(s.get("ts") or 0) >= cutoff and isinstance(s.get("used_7d"), (int, float))
    ]
    if not all_pts:
        return f'<div class="empty">{html.escape(i18n.t("report.chart.quota.empty", lang))}</div>'

    t_min = min(all_pts)
    t_max = max(max(all_pts), t_min + 60.0)
    span = t_max - t_min

    elems: list[str] = [f'<svg viewBox="0 0 {w} {h}" class="chart">']
    for pct in (0, 25, 50, 75, 100):
        y = pad_t + plot_h * (1.0 - pct / 100.0)
        elems.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" stroke="#272c3a" stroke-dasharray="3,3"/>')
        elems.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#8b95a8" font-size="11">{pct}%</text>')

    for ag in AGENTS:
        pts = sorted(
            (s for s in snaps_by_agent.get(ag, []) if float(s.get("ts") or 0) >= cutoff and isinstance(s.get("used_7d"), (int, float))),
            key=lambda r: float(r["ts"]),
        )
        if not pts:
            continue
        coords: list[str] = []
        for s in pts:
            x = pad_l + ((float(s["ts"]) - t_min) / span) * plot_w
            y = pad_t + plot_h * (1.0 - float(s["used_7d"]) / 100.0)
            coords.append(f"{x:.1f},{y:.1f}")
            tip = html.escape(
                i18n.t(
                    "report.chart.quota.tip",
                    lang,
                    agent=ag,
                    iso=str(s.get("iso", ""))[:16],
                    u7=s["used_7d"],
                    u5=s.get("used_5h"),
                )
            )
            elems.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.2" fill="{AGENT_COLORS[ag]}"><title>{tip}</title></circle>')
        if len(coords) >= 2:
            elems.append(
                f'<polyline fill="none" stroke="{AGENT_COLORS[ag]}" stroke-width="2.2" points="{" ".join(coords)}"/>'
            )

    t0_lbl = datetime.fromtimestamp(t_min).strftime("%m-%d %H:%M")
    t1_lbl = datetime.fromtimestamp(t_max).strftime("%m-%d %H:%M")
    elems.append(f'<text x="{pad_l}" y="{h - 8}" fill="#8b95a8" font-size="10">{t0_lbl}</text>')
    elems.append(f'<text x="{w - pad_r}" y="{h - 8}" text-anchor="end" fill="#8b95a8" font-size="10">{t1_lbl}</text>')
    elems.append("</svg>")
    return "\n".join(elems)


def _svg_hourly_bars(hourly: list[int], *, lang: str = i18n.DEFAULT_LANG) -> str:
    """Build a 24-hour activity intensity bar chart."""
    w, h = 860, 140
    pad_l, pad_r, pad_t, pad_b = 46, 16, 12, 24
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_v = max(hourly) if any(hourly) else 1
    slot = plot_w / 24.0
    bw = max(8.0, slot * 0.68)

    elems: list[str] = [f'<svg viewBox="0 0 {w} {h}" class="chart">']
    for hr, val in enumerate(hourly):
        bh = (val / max_v) * plot_h if val > 0 else 2.0
        x = pad_l + hr * slot + (slot - bw) / 2.0
        y = pad_t + plot_h - bh
        color = "#38bdf8" if val > 0 else "#252a38"
        tip = html.escape(
            i18n.t("report.chart.hourly.tip", lang, h=f"{hr:02d}", tokens=format_tokens(val))
        )
        elems.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="2" fill="{color}"><title>{tip}</title></rect>')
        if hr % 2 == 0:
            elems.append(f'<text x="{x + bw / 2:.1f}" y="{h - 6}" text-anchor="middle" fill="#8b95a8" font-size="10">{hr:02d}</text>')
    elems.append("</svg>")
    return "\n".join(elems)


def generate_html_report(
    data_dir: Path,
    *,
    out_path: Path | None = None,
    lang: str = i18n.DEFAULT_LANG,
) -> Path:
    """Generate a self-contained offline HTML analytics dashboard from permanent JSONL logs."""
    summary = summarize_history(data_dir, days=14)
    target = out_path if out_path is not None else (data_dir / "report.html")
    target.parent.mkdir(parents=True, exist_ok=True)

    now_str = datetime.fromtimestamp(summary["generated_at"]).strftime("%Y-%m-%d %H:%M:%S")
    w7 = summary["week_by_agent"]
    td = summary["today_by_agent"]
    al = summary["all_by_agent"]

    total_today_nc = sum(td[a]["non_cache"] for a in AGENTS)
    total_all_nc = sum(al[a]["non_cache"] for a in AGENTS)
    total_all_usd = sum(al[a]["est_usd"] for a in AGENTS)
    total_7d_usd = sum(w7[a]["est_usd"] for a in AGENTS)

    cards_html: list[str] = []
    for ag in AGENTS:
        ba = al[ag]
        b7 = w7[ag]
        bt = td[ag]
        share = (ba["est_usd"] / total_all_usd * 100.0) if total_all_usd > 0 else 0.0
        in_all = ba["input"] + ba["cache_write"]
        cards_html.append(
            f'<div class="card" style="border-top:3px solid {AGENT_COLORS[ag]}">'
            f'<div class="card-title">{ag} <span class="pill">{html.escape(i18n.t("report.card.share", lang, share=f"{share:.0f}"))}</span></div>'
            f'<div class="big">{format_usd(ba["est_usd"])} <span class="sub">{html.escape(i18n.t("report.card.value_sub", lang))}</span></div>'
            f'<div class="meta">{i18n.t("report.card.all_time", lang, inp=format_tokens(in_all), out=format_tokens(ba["output"]), cache=format_tokens(ba["cache_read"]))}</div>'
            f'<div class="meta">{html.escape(i18n.t("report.card.last_7d", lang, usd=format_usd(b7["est_usd"]), nc=format_tokens(b7["non_cache"]), turns=b7["turns"]))}</div>'
            f'<div class="meta">{html.escape(i18n.t("report.card.today", lang, usd=format_usd(bt["est_usd"]), nc=format_tokens(bt["non_cache"]), turns=bt["turns"]))}</div>'
            f"</div>"
        )

    model_rows: list[str] = []
    for m in summary["top_models_all"]:
        ag = m["agent"]
        model_rows.append(
            f"<tr>"
            f'<td><span class="dot" style="background:{AGENT_COLORS.get(ag, "#94a3b8")}"></span>{html.escape(ag)}</td>'
            f"<td><code>{html.escape(m['model'])}</code></td>"
            f"<td class='num'>{m['turns']}</td>"
            f"<td class='num'>{m.get('active_mins', 0):.0f}m</td>"
            f"<td class='num'><strong>{format_tokens(int(m.get('tok_per_min', 0)))}/m</strong></td>"
            f"<td class='num'>{format_tokens(m['input'] + m['cache_write'])}</td>"
            f"<td class='num'>{format_tokens(m['cache_read'])}</td>"
            f"<td class='num'><strong>{format_tokens(m['output'])}</strong></td>"
            f"<td class='num'><strong>{format_usd(m['est_usd'])}</strong></td>"
            f"</tr>"
        )

    html_lang = i18n.HTML_LANG_ATTR.get(lang, "en")
    subtitle_html = i18n.t(
        "report.subtitle",
        lang,
        ts=now_str,
        all_usd=format_usd(total_all_usd),
        usd_7d=format_usd(total_7d_usd),
        all_nc=format_tokens(total_all_nc),
        today_nc=format_tokens(total_today_nc),
        turns=summary["total_events"],
        snaps=summary["total_snapshots"],
    )

    doc = f"""<!doctype html>
<html lang="{html_lang}">
<head>
<meta charset="utf-8"/>
<title>{html.escape(i18n.t("report.html_title", lang))}</title>
<style>
  body {{ margin:0; padding:28px; background:#0f121a; color:#e6ebf5; font-family: ui-sans-serif, system-ui, -apple-system, 'Segoe UI', 'Microsoft YaHei', 'Malgun Gothic', 'Yu Gothic', sans-serif; }}
  .wrap {{ max-width:960px; margin:0 auto; }}
  h1 {{ margin:0 0 4px; font-size:24px; letter-spacing:0.3px; }}
  .subtitle {{ color:#8b95a8; font-size:13px; margin-bottom:20px; }}
  .grid {{ display:grid; grid-template-columns:repeat(3, 1fr); gap:14px; margin-bottom:20px; }}
  .card {{ background:#171c28; border:1px solid #262d3d; border-radius:10px; padding:16px; }}
  .card-title {{ font-weight:700; font-size:15px; display:flex; justify-content:space-between; align-items:center; }}
  .pill {{ font-size:11px; background:#232a3b; color:#cbd5e1; padding:2px 8px; border-radius:999px; font-weight:600; }}
  .big {{ font-size:26px; font-weight:700; margin:10px 0 6px; }}
  .sub {{ font-size:12px; color:#8b95a8; font-weight:400; }}
  .meta {{ font-size:12px; color:#9aa4b8; line-height:1.6; }}
  .panel {{ background:#171c28; border:1px solid #262d3d; border-radius:10px; padding:18px; margin-bottom:16px; }}
  .panel h2 {{ margin:0 0 12px; font-size:15px; color:#dce3f0; display:flex; justify-content:space-between; }}
  .legend {{ display:flex; gap:14px; font-size:12px; color:#9aa4b8; }}
  .dot {{ display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:6px; }}
  .chart {{ width:100%; height:auto; display:block; }}
  .empty {{ color:#8b95a8; font-size:13px; padding:24px 0; text-align:center; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid #232a3b; text-align:left; }}
  th {{ color:#8b95a8; font-weight:600; font-size:12px; }}
  .num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  code {{ background:#222838; padding:2px 6px; border-radius:4px; font-size:12px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{html.escape(i18n.t("report.h1", lang))}</h1>
  <div class="subtitle">
    {subtitle_html}
  </div>

  <div class="grid">
    {"".join(cards_html)}
  </div>

  <div class="panel">
    <h2>
      <span>{html.escape(i18n.t("report.chart.daily.title", lang))}</span>
      <span class="legend">
        <span><span class="dot" style="background:{AGENT_COLORS['Gemini']}"></span>Gemini</span>
        <span><span class="dot" style="background:{AGENT_COLORS['Codex']}"></span>Codex</span>
        <span><span class="dot" style="background:{AGENT_COLORS['Claude']}"></span>Claude</span>
      </span>
    </h2>
    {_svg_daily_stacked_bars(summary["day_labels"], summary["daily_non_cache"], lang=lang)}
  </div>

  <div class="panel">
    <h2><span>{html.escape(i18n.t("report.chart.quota.title", lang))}</span></h2>
    {_svg_quota_lines(summary["snapshots_by_agent"], now_ts=summary["generated_at"], lang=lang)}
  </div>

  <div class="panel">
    <h2><span>{html.escape(i18n.t("report.chart.hourly.title", lang))}</span></h2>
    {_svg_hourly_bars(summary["hourly_non_cache"], lang=lang)}
  </div>

  <div class="panel">
    <h2><span>{html.escape(i18n.t("report.table.title", lang))}</span></h2>
    <table>
      <thead>
        <tr>
          <th>{html.escape(i18n.t("report.table.col.agent", lang))}</th>
          <th>{html.escape(i18n.t("report.table.col.model", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.turns", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.active", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.burn_min", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.input", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.cache", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.output", lang))}</th>
          <th class="num">{html.escape(i18n.t("report.table.col.usd", lang))}</th>
        </tr>
      </thead>
      <tbody>
        {"".join(model_rows) or f'<tr><td colspan="9" class="empty">{html.escape(i18n.t("report.table.empty", lang))}</td></tr>'}
      </tbody>
    </table>
  </div>
</div>
</body>
</html>
"""
    target.write_text(doc, encoding="utf-8")
    return target
