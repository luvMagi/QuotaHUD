"""MCP stdio server: quota status, handoffs, hot memories, work journal, and desktop alerts.

Pure standard library implementation of the MCP stdio transport (JSON-RPC 2.0,
one message per line). Launch with `python quotahud.py --mcp` and register it
in Claude Code / Codex CLI / Gemini CLI as a stdio server.

Protocol discipline:
- stdout carries protocol messages only; diagnostics go to stderr.
- `quota_status` reads the stored snapshot by default (zero subprocesses,
  zero network). `refresh=true` is throttled to one real probe per
  `MIN_REFRESH_SECS`; this keeps agent-triggered polling inside the INV-01
  "no high-frequency background polling" line.
"""
from __future__ import annotations

import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import desktop_notify
import repo_scan
import storage

PROTOCOL_VERSION = "2025-06-18"
MIN_REFRESH_SECS = 300.0
CLAIM_MEMORY_LIMIT = 5
CLAIM_ACTIVITY_LIMIT = 10
OVERVIEW_DEFAULT_DAYS = 7
OVERVIEW_MAX_DAYS = 30
OVERVIEW_RECENT_PER_REPO = 5
# Claude's usage pathway is the statusLine hook (needs a live Claude CLI session);
# luvmagi ruled it out of the MCP quota face on 2026-12-06 as an account-safety
# precaution. The HUD itself still shows Claude; this only filters the MCP answer.
QUOTA_EXCLUDED_AGENTS: tuple[str, ...] = ("Claude",)

_TEXT = {"type": "string"}
_BOOL = {"type": "boolean"}

# Injected into the client's system prompt via the `initialize` response, so
# every connected CLI knows the alert semantics without a per-client skill.
SERVER_INSTRUCTIONS = (
    "QuotaHUD coordinates the AI CLIs working on this machine: quota headroom, "
    "work handoffs, shared hot memories, and desktop alerts.\n"
    "Alert severities (the `kind` of play_sound and notify): 'info' = a task "
    "finished or a routine FYI; 'warning' = the user must make a choice or "
    "approve something before work can continue; 'error' = something failed "
    "and a human needs to look. Pick the matching kind; do not default "
    "everything to info.\n"
    "Use notify when the user should read text (set sound=true for anything "
    "urgent); use play_sound alone when a chime is enough.\n"
    "Keep the shared work journal alive: whenever you finish a milestone, make "
    "a decision, or hit a blocker, call activity_log with one short sentence "
    "(kind: progress / decision / blocker). Do not log every tool call.\n"
    "When taking over work, or when the user asks what needs pushing forward "
    "or which projects exist, call work_overview first -- it lists repos by "
    "recent activity, open handoffs (without claiming them), and open blockers "
    "across all CLIs.\n"
    "Before handing work to another CLI, check quota_status (USED %, 100 = "
    "exhausted; Claude is intentionally not listed). Pass work across CLIs "
    "with handoff_save / handoff_claim, and record machine-local pitfalls or "
    "temporary conventions with memory_save / memory_search."
)

_KIND_DESCRIPTION = (
    "One of: info (task finished / routine FYI), warning (the user must make "
    "a choice), error (failure needs a human). Default info."
)


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """Build one MCP tool descriptor."""
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }


TOOLS: tuple[dict[str, Any], ...] = (
    _tool(
        "quota_status",
        "Current USED % quota for the Gemini (agy) and Codex CLIs from the latest local "
        "snapshot (Claude is intentionally not exposed here). Returns snapshot age; set "
        "refresh=true to request a live probe (throttled server-side, may still return "
        "the snapshot). Use this before deciding whether to hand work to another CLI.",
        {"refresh": {**_BOOL, "description": "Request a live probe when the snapshot is stale (throttled)."}},
        [],
    ),
    _tool(
        "handoff_save",
        "Save a structured work handoff for the current repo+branch so another AI CLI can "
        "take over. Replaces (expires) any previous unclaimed handoff for the same repo+branch.",
        {
            "repo": {**_TEXT, "description": "Project path (pass your current working directory)."},
            "branch": {**_TEXT, "description": "Git branch the work is on."},
            "goal": {**_TEXT, "description": "What the task is trying to achieve."},
            "done": {**_TEXT, "description": "What is already finished (files changed, state)."},
            "blockers": {**_TEXT, "description": "Where and why the work is stuck."},
            "verify": {**_TEXT, "description": "Commands that verify the work (tests, build)."},
            "next_steps": {**_TEXT, "description": "Concrete next actions for the successor."},
            "agent": {**_TEXT, "description": "Name of the CLI/agent writing the handoff."},
        },
        ["repo", "goal"],
    ),
    _tool(
        "handoff_claim",
        "Claim the newest open handoff for this repo (optionally a specific branch). "
        "Marks it claimed and returns it together with the most relevant hot memories.",
        {
            "repo": {**_TEXT, "description": "Project path (pass your current working directory)."},
            "branch": {**_TEXT, "description": "Only claim a handoff for this branch."},
            "agent": {**_TEXT, "description": "Name of the CLI/agent claiming the handoff."},
        },
        ["repo"],
    ),
    _tool(
        "memory_save",
        "Save a hot memory (environment pitfall, temporary decision, local convention) shared "
        "across all three AI CLIs. Non-pinned memories expire after 60 days.",
        {
            "content": {**_TEXT, "description": "The memory body."},
            "topic": {**_TEXT, "description": "Short searchable title."},
            "repo": {**_TEXT, "description": "Project path; omit for a global (cross-project) memory."},
            "pinned": {**_BOOL, "description": "Pinned memories never expire."},
            "agent": {**_TEXT, "description": "Name of the CLI/agent saving the memory."},
        },
        ["content", "topic"],
    ),
    _tool(
        "memory_search",
        "Full-text search hot memories (global ones plus this repo's).",
        {
            "query": {**_TEXT, "description": "Keywords to search for."},
            "repo": {**_TEXT, "description": "Project path to scope repo-specific memories."},
            "limit": {"type": "integer", "description": "Max results (default 8)."},
        },
        ["query"],
    ),
    _tool(
        "activity_log",
        "Record one work-journal entry for the current repo so another agent (or "
        "another CLI) can later see what happened here. Call it as you work: one "
        "short sentence per milestone, decision, or blocker -- not per tool call.",
        {
            "repo": {**_TEXT, "description": "Project path (pass your current working directory)."},
            "summary": {**_TEXT, "description": "One or two sentences: what was done / decided / blocked."},
            "kind": {**_TEXT, "description": "One of: progress (default), decision, blocker."},
            "branch": {**_TEXT, "description": "Git branch the work is on."},
            "agent": {**_TEXT, "description": "Name of the CLI/agent writing the entry."},
        },
        ["repo", "summary"],
    ),
    _tool(
        "work_overview",
        "Read-only cross-repo overview: repos by most recent activity, open handoffs "
        "(listed WITHOUT claiming them), open blockers, and git repos found under the "
        "user's configured roots. Call it when taking over work, or when the user asks "
        "what needs pushing forward or which projects exist.",
        {
            "days": {"type": "integer", "description": "Activity window in days (default 7, max 30)."},
            "repo": {**_TEXT, "description": "Limit the overview to one project path."},
            "include_scan": {**_BOOL, "description": "Also scan settings.json repos_roots for git repos (default true)."},
        },
        [],
    ),
    _tool(
        "notify",
        "Show a desktop notification to the user (Windows toast / Linux notify-send). "
        "Use it to announce finished long tasks (info), choices the user must make "
        "before work can continue (warning), or failures and quota alarms (error).",
        {
            "title": {**_TEXT, "description": "Notification headline."},
            "message": {**_TEXT, "description": "Notification body."},
            "sound": {**_BOOL, "description": "Also play the attention chime for `kind` (default false)."},
            "kind": {**_TEXT, "description": _KIND_DESCRIPTION},
        },
        ["title", "message"],
    ),
    _tool(
        "play_sound",
        "Play a short attention chime on the user's machine. The chimes are "
        "QuotaHUD's own bundled sounds, distinct per kind and never confusable "
        "with OS system sounds.",
        {"kind": {**_TEXT, "description": _KIND_DESCRIPTION}},
        [],
    ),
)


def _iso(ts: float) -> str:
    """Format a UNIX timestamp as a UTC ISO-8601 string."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _activity_view(row: dict[str, Any]) -> dict[str, Any]:
    """Shape one journal row for tool output (timestamps as ISO strings)."""
    return {
        "ts": _iso(float(row["created_ts"])),
        "kind": row["kind"],
        "agent": row["agent"],
        "branch": row["branch"],
        "summary": row["summary"],
        "source": row["source"],
    }


def _handoff_view(row: dict[str, Any]) -> dict[str, Any]:
    """Shape one open handoff for the overview (without claiming it)."""
    return {
        "id": row["id"],
        "branch": row["branch"],
        "goal": row["goal"],
        "agent_from": row["agent_from"],
        "created_ts": _iso(float(row["created_ts"])),
    }


def _snapshot_agents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a stored snapshot payload into per-agent USED % entries."""
    agents: list[dict[str, Any]] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "name": str(item.get("name") or ""),
            "source": str(item.get("source") or ""),
            "used_5h": None,
            "resets_5h": None,
            "used_7d": None,
            "resets_7d": None,
            "error": item.get("error"),
        }
        for win in item.get("windows") or []:
            if not isinstance(win, dict):
                continue
            label = str(win.get("label") or "")
            used = win.get("used_pct")
            resets = win.get("resets_at")
            if label in ("5h", "7d") and isinstance(used, (int, float)):
                entry[f"used_{label}"] = round(float(used), 2)
                entry[f"resets_{label}"] = _iso(float(resets)) if isinstance(resets, (int, float)) else None
        agents.append(entry)
    return agents


def _use_next_hint(agents: list[dict[str, Any]]) -> str | None:
    """Suggest the agent with the most 7d headroom (simple hint, not the full pool model)."""
    candidates = [
        a for a in agents
        if isinstance(a.get("used_7d"), (int, float)) and not a.get("error")
    ]
    if not candidates:
        return None
    best = min(candidates, key=lambda a: (a["used_7d"], a.get("used_5h") or 0.0))
    return str(best["name"]) or None


def _refresh_snapshot(data_dir: Path) -> None:
    """Run one live probe (equivalent to pressing [R] in the TUI).

    Imported lazily to keep server startup light and avoid import cycles.
    """
    import quotahud

    quotahud.fetch_all()


class McpServer:
    """Dispatches MCP JSON-RPC requests to the unified storage layer."""

    def __init__(self, data_dir: str | Path) -> None:
        """Bind the server to a QuotaHUD data directory.

        Args:
            data_dir: The QuotaHUD `data/` directory.
        """
        self.data_dir = Path(data_dir)
        self.store = storage.get_storage(self.data_dir)
        # Test seams: tests replace these to assert the no-probe guarantee and
        # to keep notification backends out of the unit test run.
        self.refresh_runner = _refresh_snapshot
        self.notifier = desktop_notify.send_notification
        self.sound_player = desktop_notify.play_sound
        self.volume_loader = desktop_notify.load_sound_volume
        self.repo_scanner = repo_scan.scan_repos

    def _chime(self, kind: str) -> dict[str, Any]:
        """Play the chime for a kind at the user's configured volume.

        The volume is re-read from ``data/settings.json`` on every call, so
        edits take effect without restarting this long-running server.
        """
        return self.sound_player(kind, volume=self.volume_loader(self.data_dir, kind))

    # ----------------------------------------------------------------- tools

    def tool_quota_status(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the latest snapshot as USED % per agent, with its age."""
        refreshed = False
        state = self.store.get_state("last_snapshot")
        age = time.time() - state[1] if state is not None else None
        if bool(args.get("refresh")) and (age is None or age >= MIN_REFRESH_SECS):
            try:
                self.refresh_runner(self.data_dir)
                refreshed = True
                state = self.store.get_state("last_snapshot")
            except Exception as exc:  # a failed probe must not kill the server
                print(f"quota refresh failed: {exc}", file=sys.stderr)
        if state is None:
            return {
                "agents": [],
                "snapshot_ts": None,
                "age_seconds": None,
                "refreshed": refreshed,
                "note": "no snapshot stored yet; run QuotaHUD once (or press [R] in the TUI)",
            }
        value, updated_ts = state
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            payload = {}
        agents = [
            a for a in _snapshot_agents(payload if isinstance(payload, dict) else {})
            if a["name"] not in QUOTA_EXCLUDED_AGENTS
        ]
        now = time.time()
        return {
            "agents": agents,
            "excluded_agents": list(QUOTA_EXCLUDED_AGENTS),
            "percent_semantics": "used (0 = untouched, 100 = quota exhausted)",
            "snapshot_ts": _iso(updated_ts),
            "age_seconds": round(max(0.0, now - updated_ts), 1),
            "refreshed": refreshed,
            "use_next": _use_next_hint(agents),
        }

    def tool_handoff_save(self, args: dict[str, Any]) -> dict[str, Any]:
        """Store a handoff, expiring older open ones for the same repo+branch."""
        repo_key = storage.normalize_repo_key(str(args.get("repo") or "."))
        handoff_id = self.store.save_handoff(
            repo_key=repo_key,
            branch=str(args.get("branch") or ""),
            goal=str(args.get("goal") or ""),
            done=str(args.get("done") or ""),
            blockers=str(args.get("blockers") or ""),
            verify=str(args.get("verify") or ""),
            next_steps=str(args.get("next_steps") or ""),
            agent_from=str(args.get("agent") or ""),
        )
        return {"handoff_id": handoff_id, "repo_key": repo_key, "status": "open"}

    def tool_handoff_claim(self, args: dict[str, Any]) -> dict[str, Any]:
        """Claim the newest open handoff and attach the most relevant memories."""
        repo_key = storage.normalize_repo_key(str(args.get("repo") or "."))
        branch = args.get("branch")
        handoff = self.store.claim_handoff(
            repo_key=repo_key,
            branch=str(branch) if isinstance(branch, str) and branch else None,
            agent_to=str(args.get("agent") or ""),
        )
        if handoff is None:
            return {"found": False, "repo_key": repo_key}
        memories = self.store.recent_memories(repo_key=repo_key, limit=CLAIM_MEMORY_LIMIT)
        return {
            "found": True,
            "handoff": handoff,
            "related_memories": [
                {"id": m["id"], "topic": m["topic"], "content": m["content"], "pinned": bool(m["pinned"])}
                for m in memories
            ],
            "recent_activities": [
                _activity_view(a)
                for a in self.store.recent_activities(repo_key=repo_key, limit=CLAIM_ACTIVITY_LIMIT)
            ],
        }

    def tool_memory_save(self, args: dict[str, Any]) -> dict[str, Any]:
        """Store a hot memory, globally or scoped to a repo."""
        repo_raw = args.get("repo")
        repo_key = storage.normalize_repo_key(str(repo_raw)) if isinstance(repo_raw, str) and repo_raw else ""
        memory_id = self.store.save_memory(
            content=str(args.get("content") or ""),
            topic=str(args.get("topic") or ""),
            repo_key=repo_key,
            pinned=bool(args.get("pinned")),
            agent=str(args.get("agent") or ""),
        )
        return {"memory_id": memory_id, "repo_key": repo_key}

    def tool_memory_search(self, args: dict[str, Any]) -> dict[str, Any]:
        """Search hot memories (global plus this repo's)."""
        repo_raw = args.get("repo")
        repo_key = storage.normalize_repo_key(str(repo_raw)) if isinstance(repo_raw, str) and repo_raw else ""
        limit_raw = args.get("limit")
        limit = int(limit_raw) if isinstance(limit_raw, int) and limit_raw > 0 else 8
        hits = self.store.search_memories(str(args.get("query") or ""), repo_key=repo_key, limit=limit)
        return {
            "results": [
                {
                    "id": m["id"],
                    "topic": m["topic"],
                    "content": m["content"],
                    "repo_key": m["repo_key"],
                    "pinned": bool(m["pinned"]),
                }
                for m in hits
            ]
        }

    def tool_activity_log(self, args: dict[str, Any]) -> dict[str, Any]:
        """Record one agent-written work-journal entry for a repo."""
        repo_key = storage.normalize_repo_key(str(args.get("repo") or "."))
        kind = str(args.get("kind") or "progress")
        if kind not in ("progress", "decision", "blocker"):
            kind = "progress"  # 'commit' is machine-only; agents cannot claim it
        activity_id = self.store.log_activity(
            repo_key=repo_key,
            summary=str(args.get("summary") or ""),
            kind=kind,
            branch=str(args.get("branch") or ""),
            agent=str(args.get("agent") or ""),
            source="agent",
        )
        return {"activity_id": activity_id, "repo_key": repo_key}

    def tool_work_overview(self, args: dict[str, Any]) -> dict[str, Any]:
        """Read-only cross-repo overview; consumes nothing (handoffs stay open)."""
        days_raw = args.get("days")
        days = (
            min(OVERVIEW_MAX_DAYS, int(days_raw))
            if isinstance(days_raw, int) and days_raw > 0
            else OVERVIEW_DEFAULT_DAYS
        )
        since = time.time() - days * 86400
        repo_raw = args.get("repo")
        repo_filter = (
            storage.normalize_repo_key(str(repo_raw))
            if isinstance(repo_raw, str) and repo_raw
            else None
        )

        active = self.store.activity_repos(since_ts=since)
        open_handoffs = self.store.open_handoffs(repo_key=repo_filter)
        newest_handoff: dict[str, dict[str, Any]] = {}
        for h in open_handoffs:  # rows arrive newest-first; keep the first per repo
            newest_handoff.setdefault(str(h["repo_key"]), h)

        entries: dict[str, dict[str, Any]] = {}
        for row in active:
            key = str(row["repo_key"])
            if repo_filter is not None and key != repo_filter:
                continue
            entries[key] = {
                "repo_key": key,
                "last_activity_ts": _iso(float(row["last_ts"])),
                "_sort_ts": float(row["last_ts"]),
                "recent": [
                    _activity_view(a)
                    for a in self.store.recent_activities(
                        repo_key=key, limit=OVERVIEW_RECENT_PER_REPO, since_ts=since
                    )
                ],
                "open_handoff": None,
            }
        for key, handoff in newest_handoff.items():
            entry = entries.get(key)
            if entry is None:
                # A repo with an open handoff belongs in the overview even when
                # its journal is silent in this window.
                entry = entries[key] = {
                    "repo_key": key,
                    "last_activity_ts": _iso(float(handoff["created_ts"])),
                    "_sort_ts": float(handoff["created_ts"]),
                    "recent": [],
                    "open_handoff": None,
                }
            entry["open_handoff"] = _handoff_view(handoff)

        repos = sorted(entries.values(), key=lambda e: e["_sort_ts"], reverse=True)
        for entry in repos:
            del entry["_sort_ts"]

        open_issues = [
            {
                "repo_key": str(h["repo_key"]),
                "text": str(h["blockers"]),
                "origin": "handoff",
                "ts": _iso(float(h["created_ts"])),
            }
            for h in open_handoffs
            if str(h["blockers"]).strip()
        ] + [
            {
                "repo_key": str(a["repo_key"]),
                "text": str(a["summary"]),
                "origin": "activity",
                "ts": _iso(float(a["created_ts"])),
            }
            for a in self.store.blocker_activities(since_ts=since)
            if repo_filter is None or str(a["repo_key"]) == repo_filter
        ]

        scanned: list[dict[str, Any]] = []
        scan_truncated = False
        include_scan = args.get("include_scan")
        if include_scan is None or bool(include_scan):
            scan = self.repo_scanner(self.data_dir)
            scan_truncated = bool(scan.get("truncated"))
            for repo in scan.get("repos") or []:
                key = str(repo.get("repo_key") or "")
                if key in entries:
                    continue  # the journal already covers this repo
                if repo_filter is not None and key != repo_filter:
                    continue
                ts = repo.get("last_commit_ts")
                scanned.append({
                    "path": str(repo.get("path") or ""),
                    "last_commit_ts": _iso(float(ts)) if isinstance(ts, (int, float)) else None,
                    "last_commit_subject": str(repo.get("last_commit_subject") or ""),
                })

        return {
            "window_days": days,
            "repos": repos,
            "open_issues": open_issues,
            "scanned_repos": scanned,
            "scan_truncated": scan_truncated,
        }

    def tool_notify(self, args: dict[str, Any]) -> dict[str, Any]:
        """Show a desktop notification, optionally with the kind's attention chime."""
        result = self.notifier(str(args.get("title") or ""), str(args.get("message") or ""))
        if bool(args.get("sound")):
            result = {**result, "sound": self._chime(str(args.get("kind") or "info"))}
        return result

    def tool_play_sound(self, args: dict[str, Any]) -> dict[str, Any]:
        """Play a short attention sound."""
        return self._chime(str(args.get("kind") or "info"))

    # -------------------------------------------------------------- dispatch

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Route one tools/call to its implementation."""
        handlers = {
            "quota_status": self.tool_quota_status,
            "handoff_save": self.tool_handoff_save,
            "handoff_claim": self.tool_handoff_claim,
            "memory_save": self.tool_memory_save,
            "memory_search": self.tool_memory_search,
            "activity_log": self.tool_activity_log,
            "work_overview": self.tool_work_overview,
            "notify": self.tool_notify,
            "play_sound": self.tool_play_sound,
        }
        handler = handlers.get(name)
        if handler is None:
            raise KeyError(name)
        return handler(args)

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC message; return the response (None for notifications)."""
        msg_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        if method.startswith("notifications/"):
            return None
        if msg_id is None:
            return None  # unknown notification: nothing to answer

        if method == "initialize":
            from quotahud import __version__

            requested = params.get("protocolVersion")
            return _result(msg_id, {
                "protocolVersion": requested if isinstance(requested, str) and requested else PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "quotahud", "version": __version__},
                "instructions": SERVER_INSTRUCTIONS,
            })
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": list(TOOLS)})
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            if name not in {t["name"] for t in TOOLS}:
                return _error(msg_id, -32602, f"unknown tool: {name}")
            try:
                payload = self._call_tool(name, args)
            except Exception as exc:  # tool failure is a tool result, not a protocol error
                return _result(msg_id, {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                })
            return _result(msg_id, {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": False,
            })
        return _error(msg_id, -32601, f"method not found: {method}")


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC success response."""
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    """Build a JSON-RPC error response."""
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def serve(
    data_dir: str | Path,
    *,
    rfile: io.TextIOBase | None = None,
    wfile: io.TextIOBase | None = None,
    encoding: str = "utf-8",
) -> int:
    """Run the MCP stdio loop until EOF.

    Args:
        data_dir: The QuotaHUD `data/` directory.
        rfile: Input stream (defaults to a UTF-8 wrapper over stdin).
        wfile: Output stream (defaults to a UTF-8 wrapper over stdout).
        encoding: Encoding for the default stdin/stdout wrappers.

    Returns:
        Process exit code (always 0; protocol errors are answered in-band).
    """
    if rfile is None:
        rfile = io.TextIOWrapper(sys.stdin.buffer, encoding=encoding, newline="")
    if wfile is None:
        wfile = io.TextIOWrapper(sys.stdout.buffer, encoding=encoding, newline="\n")

    server = McpServer(data_dir)
    for line in rfile:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _write(wfile, _error(None, -32700, "parse error"))
            continue
        if not isinstance(message, dict):
            _write(wfile, _error(None, -32600, "invalid request"))
            continue
        response = server.handle(message)
        if response is not None:
            _write(wfile, response)
    return 0


def _write(wfile: io.TextIOBase, message: dict[str, Any]) -> None:
    """Write one JSON-RPC message as a single line and flush."""
    wfile.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    wfile.flush()
