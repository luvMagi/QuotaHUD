"""Unified local SQLite storage for QuotaHUD (quota snapshots, token ledger, handoffs, memories).

Single-file database at `data/quotahud.db` (WAL mode, FTS5 when available).
This module is the only place that touches SQLite; `history_store` and
`mcp_server` consume it.

Legacy JSONL/JSON state files (`token_events.jsonl`, `quota_snapshots.jsonl`,
`ingest_state.json`, `last_snapshot.json`) are imported once, idempotently,
then left untouched on disk as a cold backup. They are never written again
and never deleted.

User-maintained config files (`settings.json`, `pricing.json`,
`window_pos.json`) and the statusLine hook contract (`claude.json`) stay as
plain JSON files and are not managed here.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DB_FILENAME = "quotahud.db"
SCHEMA_VERSION = 1
MEMORY_TTL_SECS = 60 * 86400  # non-pinned memories expire 60 days after last update
ACTIVITY_TTL_SECS = 30 * 86400  # the work journal only answers "recently"; no pinning
ACTIVITY_KINDS = ("progress", "decision", "blocker", "commit")
ACTIVITY_SOURCES = ("agent", "git-hook", "scan")
_GIT_CLIMB_LIMIT = 40

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS quota_snapshots(
      id INTEGER PRIMARY KEY, ts REAL NOT NULL, iso TEXT NOT NULL,
      date TEXT NOT NULL, hour INTEGER NOT NULL,
      agent TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
      used_5h REAL, resets_5h REAL, used_7d REAL, resets_7d REAL,
      UNIQUE(ts, agent))
    """,
    "CREATE INDEX IF NOT EXISTS idx_snap_agent_ts ON quota_snapshots(agent, ts)",
    """
    CREATE TABLE IF NOT EXISTS token_events(
      key TEXT PRIMARY KEY, ts REAL NOT NULL, iso TEXT NOT NULL,
      date TEXT NOT NULL, hour INTEGER NOT NULL,
      agent TEXT NOT NULL, model TEXT NOT NULL,
      input_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
      cache_write_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
      reasoning_tokens INTEGER NOT NULL, non_cache_tokens INTEGER NOT NULL,
      total_tokens INTEGER NOT NULL)
    """,
    "CREATE INDEX IF NOT EXISTS idx_ev_date ON token_events(date)",
    "CREATE INDEX IF NOT EXISTS idx_ev_agent_ts ON token_events(agent, ts)",
    "CREATE TABLE IF NOT EXISTS ingest_files(path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS app_state(
      key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_ts REAL NOT NULL)
    """,
    """
    CREATE TABLE IF NOT EXISTS handoffs(
      id INTEGER PRIMARY KEY, repo_key TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'open',
      created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
      agent_from TEXT NOT NULL DEFAULT '', agent_to TEXT NOT NULL DEFAULT '',
      goal TEXT NOT NULL, done TEXT NOT NULL DEFAULT '', blockers TEXT NOT NULL DEFAULT '',
      verify TEXT NOT NULL DEFAULT '', next_steps TEXT NOT NULL DEFAULT '')
    """,
    "CREATE INDEX IF NOT EXISTS idx_handoff_repo ON handoffs(repo_key, branch, status)",
    """
    CREATE TABLE IF NOT EXISTS memories(
      id INTEGER PRIMARY KEY, repo_key TEXT NOT NULL DEFAULT '',
      created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
      agent TEXT NOT NULL DEFAULT '', pinned INTEGER NOT NULL DEFAULT 0,
      expires_ts REAL,
      topic TEXT NOT NULL, content TEXT NOT NULL)
    """,
    """
    CREATE TABLE IF NOT EXISTS activities(
      id INTEGER PRIMARY KEY, repo_key TEXT NOT NULL,
      branch TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '',
      kind TEXT NOT NULL DEFAULT 'progress'
        CHECK(kind IN ('progress','decision','blocker','commit')),
      summary TEXT NOT NULL,
      ref TEXT NOT NULL DEFAULT '',
      source TEXT NOT NULL DEFAULT 'agent'
        CHECK(source IN ('agent','git-hook','scan')),
      created_ts REAL NOT NULL)
    """,
    "CREATE INDEX IF NOT EXISTS idx_act_repo_ts ON activities(repo_key, created_ts)",
    # One row per commit even when the git hook and an on-demand scan both see it.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_act_commit ON activities(repo_key, ref) WHERE ref != ''",
)

_FTS_STATEMENTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
      USING fts5(topic, content, content='memories', content_rowid='id')
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
      INSERT INTO memories_fts(rowid, topic, content) VALUES (new.id, new.topic, new.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
      INSERT INTO memories_fts(memories_fts, rowid, topic, content)
        VALUES('delete', old.id, old.topic, old.content);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
      INSERT INTO memories_fts(memories_fts, rowid, topic, content)
        VALUES('delete', old.id, old.topic, old.content);
      INSERT INTO memories_fts(rowid, topic, content) VALUES (new.id, new.topic, new.content);
    END
    """,
)

_TOKEN_EVENT_FIELDS: tuple[str, ...] = (
    "key", "ts", "iso", "date", "hour", "agent", "model",
    "input_tokens", "cache_read_tokens", "cache_write_tokens",
    "output_tokens", "reasoning_tokens", "non_cache_tokens", "total_tokens",
)

_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "ts", "iso", "date", "hour", "agent", "source",
    "used_5h", "resets_5h", "used_7d", "resets_7d",
)


def _read_jsonl(path: Path, *, encoding: str = "utf-8") -> list[dict[str, Any]]:
    """Read all valid JSON objects from a JSONL file, skipping malformed lines."""
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding=encoding, errors="ignore") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


def _parse_origin_url(config_text: str) -> str | None:
    """Extract the `[remote "origin"]` url from a raw `.git/config` text."""
    section: str | None = None
    for raw_line in config_text.splitlines():
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if section == 'remote "origin"' and line.lower().startswith("url"):
            _, _, value = line.partition("=")
            value = value.strip()
            if value:
                return value
    return None


def _normalize_git_url(url: str) -> str | None:
    """Normalize a git remote url to a lowercase `host/owner/repo` key."""
    cleaned = url.strip()
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    # scp-like syntax: git@github.com:owner/repo
    m = re.match(r"^[\w.-]+@([\w.-]+):(.+)$", cleaned)
    if m:
        return f"{m.group(1)}/{m.group(2)}".lower().rstrip("/")
    # scheme syntax: https://github.com/owner/repo, ssh://git@github.com/owner/repo
    m = re.match(r"^[a-z+]+://(?:[\w.-]+@)?([\w.-]+(?::\d+)?)/(.+)$", cleaned, re.IGNORECASE)
    if m:
        host = m.group(1).split(":")[0]
        return f"{host}/{m.group(2)}".lower().rstrip("/")
    return None


def _fold_path_key(raw_path: str) -> str:
    """Fold a Windows or WSL path into a shared lowercase `<drive>:/<rest>` key."""
    text = raw_path.replace("\\", "/").rstrip("/")
    m = re.match(r"^/mnt/([a-z])(/.*)?$", text, re.IGNORECASE)
    if m:
        rest = m.group(2) or ""
        return f"{m.group(1).lower()}:{rest}".lower()
    return text.lower()


def normalize_repo_key(path: str | Path, *, encoding: str = "utf-8") -> str:
    """Map a project path to a stable repo key shared across Windows and WSL.

    Prefers the git `origin` remote (`host/owner/repo`); falls back to a folded
    lowercase path key. Never raises for nonexistent or odd paths.

    Args:
        path: Any path inside (or claiming to be inside) a project.
        encoding: Encoding used to read `.git/config`.

    Returns:
        A lowercase stable key, e.g. `github.com/luvmagi/quotahud` or `c:/work/x`.
    """
    raw = str(path).strip() or "."
    try:
        # Keep WSL-style (`/mnt/c/...`) and drive-letter paths as-is: joining them
        # onto cwd on the other platform would fabricate a wrong key.
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            candidate = Path(raw)
        else:
            candidate = Path.cwd() / raw
        probe = candidate
        for _ in range(_GIT_CLIMB_LIMIT):
            config_path = probe / ".git" / "config"
            try:
                if config_path.is_file():
                    url = _parse_origin_url(config_path.read_text(encoding=encoding, errors="ignore"))
                    if url:
                        key = _normalize_git_url(url)
                        if key:
                            return key
                    break  # found a repo without a usable origin: fold its root path
            except OSError:
                break
            if probe.parent == probe:
                break
            probe = probe.parent
        else:
            probe = candidate
        root = probe if (probe / ".git").exists() else candidate
        return _fold_path_key(str(root))
    except (OSError, ValueError):
        return _fold_path_key(raw)


class Storage:
    """Thread-safe access to the unified QuotaHUD SQLite database.

    Each thread gets its own connection (WAL mode makes concurrent readers and
    a writer safe across both threads and processes).

    Attributes:
        data_dir: Directory holding the database and legacy files.
        migration_report: Result of the one-time legacy import (empty dict when
            the import had already been done by a previous run).
    """

    def __init__(self, data_dir: str | Path) -> None:
        """Open (and create/migrate if needed) the database under `data_dir`.

        Args:
            data_dir: The QuotaHUD `data/` directory.
        """
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._fts_available = False
        self.migration_report: dict[str, Any] = {}
        conn = self._connect()
        self._init_schema(conn)
        self._migrate_legacy(conn)
        self.purge_expired_memories()

    @property
    def db_path(self) -> Path:
        """Return the SQLite database file path."""
        return self.data_dir / DB_FILENAME

    def _connect(self) -> sqlite3.Connection:
        """Return this thread's connection, creating it on first use."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close this thread's connection if it exists."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        """Create tables, indexes, and the FTS index when the build supports it."""
        with conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
        try:
            with conn:
                for stmt in _FTS_STATEMENTS:
                    conn.execute(stmt)
            self._fts_available = True
        except sqlite3.OperationalError:
            # FTS5 missing from this sqlite build; memory_search falls back to LIKE.
            self._fts_available = False

    # ------------------------------------------------------------------ meta

    def get_meta(self, key: str) -> str | None:
        """Return a value from the `meta` table, or None when absent."""
        row = self._connect().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        """Insert or replace a `meta` table entry."""
        conn = self._connect()
        with conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ------------------------------------------------- one-time legacy import

    def _migrate_legacy(self, conn: sqlite3.Connection, *, encoding: str = "utf-8") -> None:
        """Import legacy JSONL/JSON state once; guard with `meta.migrated_legacy`.

        Legacy files are read-only inputs here: they are never rewritten or
        deleted, and after this import they are never consulted again.
        """
        if self.get_meta("migrated_legacy") is not None:
            return
        started = time.perf_counter()

        events = _read_jsonl(self.data_dir / "token_events.jsonl", encoding=encoding)
        snaps = _read_jsonl(self.data_dir / "quota_snapshots.jsonl", encoding=encoding)
        imported_events = self.insert_token_events(events)
        imported_snaps = self.insert_quota_snapshots(snaps)

        ingest_path = self.data_dir / "ingest_state.json"
        imported_cursor = 0
        if ingest_path.exists():
            try:
                data = json.loads(ingest_path.read_text(encoding=encoding))
                files = data.get("files") if isinstance(data, dict) else None
                if isinstance(files, dict):
                    mtimes = {str(k): int(v) for k, v in files.items() if isinstance(v, int)}
                    self.set_ingest_mtimes(mtimes)
                    imported_cursor = len(mtimes)
            except (OSError, json.JSONDecodeError, ValueError):
                pass

        snapshot_path = self.data_dir / "last_snapshot.json"
        imported_snapshot_state = False
        if snapshot_path.exists():
            try:
                raw = snapshot_path.read_text(encoding=encoding)
                json.loads(raw)  # only import a parseable payload
                self.set_state("last_snapshot", raw)
                imported_snapshot_state = True
            except (OSError, json.JSONDecodeError):
                pass

        self.set_meta("migrated_legacy", "1")
        self.migration_report = {
            "imported_token_events": imported_events,
            "imported_quota_snapshots": imported_snaps,
            "imported_ingest_cursor": imported_cursor,
            "imported_last_snapshot": imported_snapshot_state,
            "duration_s": round(time.perf_counter() - started, 3),
        }

    # ----------------------------------------------------------- token events

    def known_token_keys(self) -> set[str]:
        """Return every stored token event key (for ingest deduplication)."""
        rows = self._connect().execute("SELECT key FROM token_events").fetchall()
        return {str(r["key"]) for r in rows}

    def insert_token_events(self, records: list[dict[str, Any]]) -> int:
        """Insert normalized token events, ignoring duplicates by `key`.

        Returns:
            The number of rows actually inserted.
        """
        rows = [
            tuple(rec.get(f) for f in _TOKEN_EVENT_FIELDS)
            for rec in records
            if isinstance(rec.get("key"), str)
        ]
        if not rows:
            return 0
        conn = self._connect()
        with conn:
            before = conn.total_changes
            conn.executemany(
                f"INSERT OR IGNORE INTO token_events({','.join(_TOKEN_EVENT_FIELDS)}) "
                f"VALUES({','.join('?' * len(_TOKEN_EVENT_FIELDS))})",
                rows,
            )
            return conn.total_changes - before

    def load_token_events(self) -> list[dict[str, Any]]:
        """Return all token events as plain dicts (same shape as the old JSONL)."""
        rows = self._connect().execute("SELECT * FROM token_events ORDER BY ts").fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------- quota snapshots

    def insert_quota_snapshots(self, records: list[dict[str, Any]]) -> int:
        """Insert quota snapshot records, ignoring duplicates by `(ts, agent)`.

        Returns:
            The number of rows actually inserted.
        """
        rows = [
            tuple(rec.get(f) for f in _SNAPSHOT_FIELDS)
            for rec in records
            if rec.get("ts") is not None and rec.get("agent")
        ]
        if not rows:
            return 0
        conn = self._connect()
        with conn:
            before = conn.total_changes
            conn.executemany(
                f"INSERT OR IGNORE INTO quota_snapshots({','.join(_SNAPSHOT_FIELDS)}) "
                f"VALUES({','.join('?' * len(_SNAPSHOT_FIELDS))})",
                rows,
            )
            return conn.total_changes - before

    def load_quota_snapshots(self) -> list[dict[str, Any]]:
        """Return all quota snapshots as plain dicts ordered by timestamp."""
        rows = self._connect().execute(
            "SELECT ts, iso, date, hour, agent, source, used_5h, resets_5h, used_7d, resets_7d "
            "FROM quota_snapshots ORDER BY ts"
        ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------- ingest cursor

    def ingest_mtimes(self) -> dict[str, int]:
        """Return the `source file -> mtime_ns` incremental scan cursor."""
        rows = self._connect().execute("SELECT path, mtime_ns FROM ingest_files").fetchall()
        return {str(r["path"]): int(r["mtime_ns"]) for r in rows}

    def set_ingest_mtimes(self, mtimes: dict[str, int]) -> None:
        """Upsert incremental scan cursor entries."""
        if not mtimes:
            return
        conn = self._connect()
        with conn:
            conn.executemany(
                "INSERT INTO ingest_files(path, mtime_ns) VALUES(?, ?) "
                "ON CONFLICT(path) DO UPDATE SET mtime_ns = excluded.mtime_ns",
                list(mtimes.items()),
            )

    # --------------------------------------------------------------- app state

    def get_state(self, key: str) -> tuple[str, float] | None:
        """Return `(value, updated_ts)` for an app state key, or None."""
        row = self._connect().execute(
            "SELECT value, updated_ts FROM app_state WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        return str(row["value"]), float(row["updated_ts"])

    def set_state(self, key: str, value: str, *, now_ts: float | None = None) -> None:
        """Insert or replace an app state entry with an update timestamp."""
        ts = time.time() if now_ts is None else float(now_ts)
        conn = self._connect()
        with conn:
            conn.execute(
                "INSERT INTO app_state(key, value, updated_ts) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_ts = excluded.updated_ts",
                (key, value, ts),
            )

    # ---------------------------------------------------------------- handoffs

    def save_handoff(
        self,
        *,
        repo_key: str,
        branch: str = "",
        goal: str,
        done: str = "",
        blockers: str = "",
        verify: str = "",
        next_steps: str = "",
        agent_from: str = "",
        now_ts: float | None = None,
    ) -> int:
        """Store a new open handoff, expiring older open ones for the same repo+branch.

        Returns:
            The new handoff row id.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        conn = self._connect()
        with conn:
            conn.execute(
                "UPDATE handoffs SET status = 'expired', updated_ts = ? "
                "WHERE repo_key = ? AND branch = ? AND status = 'open'",
                (ts, repo_key, branch),
            )
            cur = conn.execute(
                "INSERT INTO handoffs(repo_key, branch, status, created_ts, updated_ts, "
                "agent_from, goal, done, blockers, verify, next_steps) "
                "VALUES(?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)",
                (repo_key, branch, ts, ts, agent_from, goal, done, blockers, verify, next_steps),
            )
            return int(cur.lastrowid or 0)

    def claim_handoff(
        self,
        *,
        repo_key: str,
        branch: str | None = None,
        agent_to: str = "",
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Claim the newest open handoff for a repo (optionally a specific branch).

        Marks the handoff `claimed` and returns it as a dict, or None when no
        open handoff exists.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        conn = self._connect()
        if branch is not None:
            row = conn.execute(
                "SELECT * FROM handoffs WHERE repo_key = ? AND branch = ? AND status = 'open' "
                "ORDER BY created_ts DESC LIMIT 1",
                (repo_key, branch),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM handoffs WHERE repo_key = ? AND status = 'open' "
                "ORDER BY created_ts DESC LIMIT 1",
                (repo_key,),
            ).fetchone()
        if row is None:
            return None
        with conn:
            conn.execute(
                "UPDATE handoffs SET status = 'claimed', agent_to = ?, updated_ts = ? WHERE id = ?",
                (agent_to, ts, row["id"]),
            )
        claimed = dict(row)
        claimed["status"] = "claimed"
        claimed["agent_to"] = agent_to
        claimed["updated_ts"] = ts
        return claimed

    # ---------------------------------------------------------------- memories

    def save_memory(
        self,
        *,
        content: str,
        topic: str,
        repo_key: str = "",
        pinned: bool = False,
        agent: str = "",
        now_ts: float | None = None,
    ) -> int:
        """Store a hot memory; non-pinned memories get a 60-day expiry.

        Returns:
            The new memory row id.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        expires = None if pinned else ts + MEMORY_TTL_SECS
        conn = self._connect()
        with conn:
            cur = conn.execute(
                "INSERT INTO memories(repo_key, created_ts, updated_ts, agent, pinned, "
                "expires_ts, topic, content) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (repo_key, ts, ts, agent, 1 if pinned else 0, expires, topic, content),
            )
            return int(cur.lastrowid or 0)

    def search_memories(
        self,
        query: str,
        *,
        repo_key: str = "",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Full-text search memories (global ones plus the given repo's).

        Tries FTS5 first; falls back to a LIKE scan when FTS is unavailable or
        finds nothing (the FTS tokenizer treats a contiguous CJK run as one
        token, so substring queries in Chinese need the fallback).
        """
        results: list[dict[str, Any]] = []
        conn = self._connect()
        if self._fts_available and query.strip():
            phrase = '"' + query.replace('"', '""') + '"'
            try:
                rows = conn.execute(
                    "SELECT m.* FROM memories_fts f JOIN memories m ON m.id = f.rowid "
                    "WHERE memories_fts MATCH ? AND (m.repo_key = '' OR m.repo_key = ?) "
                    "ORDER BY rank LIMIT ?",
                    (phrase, repo_key, int(limit)),
                ).fetchall()
                results = [dict(r) for r in rows]
            except sqlite3.OperationalError:
                results = []
        if not results:
            like = f"%{query}%"
            rows = conn.execute(
                "SELECT * FROM memories "
                "WHERE (topic LIKE ? OR content LIKE ?) AND (repo_key = '' OR repo_key = ?) "
                "ORDER BY pinned DESC, updated_ts DESC LIMIT ?",
                (like, like, repo_key, int(limit)),
            ).fetchall()
            results = [dict(r) for r in rows]
        return results

    def recent_memories(self, *, repo_key: str, limit: int = 5) -> list[dict[str, Any]]:
        """Return the most relevant recent memories for a repo (pinned first)."""
        rows = self._connect().execute(
            "SELECT * FROM memories WHERE repo_key = '' OR repo_key = ? "
            "ORDER BY pinned DESC, updated_ts DESC LIMIT ?",
            (repo_key, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- activities

    def log_activity(
        self,
        *,
        repo_key: str,
        summary: str,
        kind: str = "progress",
        branch: str = "",
        agent: str = "",
        ref: str = "",
        source: str = "agent",
        now_ts: float | None = None,
    ) -> int:
        """Store one work-journal entry; rows older than the 30-day TTL are purged.

        A non-empty ``ref`` (commit hash) deduplicates per repo: logging the
        same commit twice (git hook + scan) keeps a single row.

        Returns:
            The new row id, or 0 when the entry was a duplicate commit.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        if kind not in ACTIVITY_KINDS:
            kind = "progress"
        if source not in ACTIVITY_SOURCES:
            source = "agent"
        conn = self._connect()
        with conn:
            conn.execute(
                "DELETE FROM activities WHERE created_ts < ?",
                (time.time() - ACTIVITY_TTL_SECS,),
            )
            cur = conn.execute(
                "INSERT OR IGNORE INTO activities(repo_key, branch, agent, kind, summary, "
                "ref, source, created_ts) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (repo_key, branch, agent, kind, summary, ref, source, ts),
            )
            if cur.rowcount <= 0:
                return 0
            return int(cur.lastrowid or 0)

    def recent_activities(
        self,
        *,
        repo_key: str,
        limit: int = 10,
        since_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return a repo's newest journal entries, optionally within a window."""
        conn = self._connect()
        if since_ts is None:
            rows = conn.execute(
                "SELECT * FROM activities WHERE repo_key = ? "
                "ORDER BY created_ts DESC LIMIT ?",
                (repo_key, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM activities WHERE repo_key = ? AND created_ts >= ? "
                "ORDER BY created_ts DESC LIMIT ?",
                (repo_key, float(since_ts), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def activity_repos(self, *, since_ts: float) -> list[dict[str, Any]]:
        """Return repos with journal activity since the timestamp, newest first."""
        rows = self._connect().execute(
            "SELECT repo_key, MAX(created_ts) AS last_ts, COUNT(*) AS entries "
            "FROM activities WHERE created_ts >= ? "
            "GROUP BY repo_key ORDER BY last_ts DESC",
            (float(since_ts),),
        ).fetchall()
        return [dict(r) for r in rows]

    def blocker_activities(self, *, since_ts: float) -> list[dict[str, Any]]:
        """Return `kind = blocker` journal entries since the timestamp, newest first."""
        rows = self._connect().execute(
            "SELECT * FROM activities WHERE kind = 'blocker' AND created_ts >= ? "
            "ORDER BY created_ts DESC",
            (float(since_ts),),
        ).fetchall()
        return [dict(r) for r in rows]

    def open_handoffs(self, *, repo_key: str | None = None) -> list[dict[str, Any]]:
        """List open handoffs without claiming them (read-only overview face)."""
        conn = self._connect()
        if repo_key is None:
            rows = conn.execute(
                "SELECT * FROM handoffs WHERE status = 'open' ORDER BY created_ts DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM handoffs WHERE status = 'open' AND repo_key = ? "
                "ORDER BY created_ts DESC",
                (repo_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def purge_expired_memories(self, *, now_ts: float | None = None) -> int:
        """Delete non-pinned memories whose expiry has passed.

        Returns:
            The number of memories deleted.
        """
        ts = time.time() if now_ts is None else float(now_ts)
        conn = self._connect()
        with conn:
            # cursor.rowcount, not total_changes: the FTS sync triggers would
            # otherwise inflate the count with their bookkeeping rows.
            cur = conn.execute(
                "DELETE FROM memories WHERE pinned = 0 AND expires_ts IS NOT NULL AND expires_ts < ?",
                (ts,),
            )
            return max(0, cur.rowcount)


_STORES: dict[str, Storage] = {}
_STORES_LOCK = threading.Lock()


def get_storage(data_dir: str | Path) -> Storage:
    """Return the process-wide shared Storage for a data directory."""
    key = str(Path(data_dir).resolve())
    with _STORES_LOCK:
        store = _STORES.get(key)
        if store is None:
            store = Storage(data_dir)
            _STORES[key] = store
        return store


def close_storage(data_dir: str | Path) -> None:
    """Close and evict the cached Storage for a data directory.

    Needed on Windows, where an open connection keeps the database file locked
    (e.g. tests cleaning up a TemporaryDirectory). Only the calling thread's
    connection is closed; other threads' connections close with their threads.
    """
    key = str(Path(data_dir).resolve())
    with _STORES_LOCK:
        store = _STORES.pop(key, None)
    if store is not None:
        store.close()
