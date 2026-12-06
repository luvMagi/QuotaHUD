"""Unit tests for the MCP stdio server (protocol loop, tool face, refresh throttle)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcp_server  # noqa: E402
import storage  # noqa: E402

TOOL_NAMES = {
    "quota_status", "handoff_save", "handoff_claim",
    "memory_save", "memory_search", "activity_log", "work_overview",
    "notify", "play_sound",
}


def _snapshot_payload(used_7d_by_agent: dict[str, float]) -> str:
    """Build a stored last-snapshot payload with one 7d window per agent."""
    items = [
        {
            "name": name,
            "source": "test",
            "updated_at": None,
            "plan": None,
            "error": None,
            "windows": [
                {"label": "7d", "used_pct": used, "resets_at": None, "duration_seconds": 604800},
                {"label": "5h", "used_pct": 1.0, "resets_at": None, "duration_seconds": 18000},
            ],
        }
        for name, used in used_7d_by_agent.items()
    ]
    return json.dumps({"saved_at": time.time(), "items": items})


def _run_protocol(data_dir: str, lines: list[dict[str, object]]) -> list[dict[str, object]]:
    """Feed JSON-RPC messages through serve() and return the parsed responses."""
    raw_in = "\n".join(json.dumps(line) for line in lines) + "\n"
    rfile = io.StringIO(raw_in)
    wfile = io.StringIO()
    exit_code = mcp_server.serve(data_dir, rfile=rfile, wfile=wfile)
    assert exit_code == 0
    return [json.loads(line) for line in wfile.getvalue().splitlines() if line.strip()]


class ProtocolTests(unittest.TestCase):
    def test_initialize_tools_list_and_unknown_method(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            responses = _run_protocol(tmp, [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "no/such/method"},
                {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            ])
            by_id = {r["id"]: r for r in responses}
            self.assertEqual(len(responses), 4)  # the notification gets no response

            init = by_id[1]["result"]
            self.assertEqual(init["protocolVersion"], "2025-06-18")
            self.assertEqual(init["serverInfo"]["name"], "quotahud")
            self.assertIn("tools", init["capabilities"])
            # Server instructions reach the client's system prompt; they must
            # spell out the three alert severities.
            for kind in ("info", "warning", "error"):
                self.assertIn(kind, init["instructions"])

            tools = by_id[2]["result"]["tools"]
            self.assertEqual({t["name"] for t in tools}, TOOL_NAMES)
            for tool in tools:
                self.assertIn("inputSchema", tool)
                self.assertEqual(tool["inputSchema"]["type"], "object")

            self.assertEqual(by_id[3]["error"]["code"], -32601)
            self.assertEqual(by_id[4]["result"], {})

    def test_malformed_line_and_unknown_tool_do_not_kill_the_loop(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            rfile = io.StringIO(
                "this is not json\n"
                + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "bogus_tool", "arguments": {}}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
            )
            wfile = io.StringIO()
            self.assertEqual(mcp_server.serve(tmp, rfile=rfile, wfile=wfile), 0)
            responses = [json.loads(line) for line in wfile.getvalue().splitlines()]
            self.assertEqual(responses[0]["error"]["code"], -32700)
            self.assertEqual(responses[1]["error"]["code"], -32602)
            self.assertEqual(responses[2]["result"], {})

    def test_stdout_purity_every_line_is_json_rpc(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            rfile = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
            wfile = io.StringIO()
            mcp_server.serve(tmp, rfile=rfile, wfile=wfile)
            for line in wfile.getvalue().splitlines():
                parsed = json.loads(line)  # raises if any non-protocol output leaked
                self.assertEqual(parsed.get("jsonrpc"), "2.0")


class QuotaStatusTests(unittest.TestCase):
    def test_default_reads_snapshot_without_probing(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            probes: list[Path] = []
            server.refresh_runner = lambda d: probes.append(d)
            server.store.set_state(
                "last_snapshot", _snapshot_payload({"Gemini": 80.0, "Codex": 30.0, "Claude": 95.0})
            )

            result = server.tool_quota_status({})
            self.assertEqual(probes, [])
            self.assertFalse(result["refreshed"])
            self.assertIsNotNone(result["snapshot_ts"])
            self.assertLess(result["age_seconds"], 5.0)
            by_name = {a["name"]: a for a in result["agents"]}
            self.assertEqual(by_name["Codex"]["used_7d"], 30.0)
            self.assertEqual(result["use_next"], "Codex")
            self.assertIn("used", result["percent_semantics"])
            # Claude is deliberately absent from the MCP quota face (2026-12-06 ruling).
            self.assertNotIn("Claude", by_name)
            self.assertEqual(result["excluded_agents"], ["Claude"])

    def test_claude_is_excluded_even_when_it_has_most_headroom(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            server.refresh_runner = lambda d: None
            server.store.set_state(
                "last_snapshot", _snapshot_payload({"Gemini": 90.0, "Codex": 50.0, "Claude": 1.0})
            )
            result = server.tool_quota_status({})
            self.assertEqual(result["use_next"], "Codex")  # never Claude
            self.assertEqual({a["name"] for a in result["agents"]}, {"Gemini", "Codex"})

    def test_refresh_is_throttled_when_snapshot_is_fresh(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            probes: list[Path] = []
            server.refresh_runner = lambda d: probes.append(d)
            server.store.set_state("last_snapshot", _snapshot_payload({"Claude": 10.0}))

            result = server.tool_quota_status({"refresh": True})
            self.assertEqual(probes, [])  # fresh snapshot: the probe must be skipped
            self.assertFalse(result["refreshed"])

    def test_refresh_runs_when_snapshot_is_stale(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            probes: list[Path] = []
            server.refresh_runner = lambda d: probes.append(d)
            stale_ts = time.time() - mcp_server.MIN_REFRESH_SECS - 10
            server.store.set_state(
                "last_snapshot", _snapshot_payload({"Claude": 10.0}), now_ts=stale_ts
            )

            result = server.tool_quota_status({"refresh": True})
            self.assertEqual(len(probes), 1)
            self.assertTrue(result["refreshed"])

    def test_no_snapshot_yet_returns_explicit_note(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            server.refresh_runner = lambda d: None
            result = server.tool_quota_status({})
            self.assertEqual(result["agents"], [])
            self.assertIsNone(result["snapshot_ts"])
            self.assertIn("no snapshot", result["note"])


class HandoffAndMemoryToolTests(unittest.TestCase):
    def test_handoff_roundtrip_with_related_memories(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            repo = str(Path(tmp) / "work")

            server.tool_memory_save({
                "content": "Windows 终端要先 chcp 65001", "topic": "编码坑", "repo": repo,
            })
            saved = server.tool_handoff_save({
                "repo": repo, "branch": "main", "goal": "finish the storage layer",
                "done": "schema + migration", "next_steps": "wire the TUI", "agent": "Claude",
            })
            self.assertGreater(saved["handoff_id"], 0)

            claimed = server.tool_handoff_claim({"repo": repo, "branch": "main", "agent": "Codex"})
            self.assertTrue(claimed["found"])
            self.assertEqual(claimed["handoff"]["goal"], "finish the storage layer")
            self.assertEqual(claimed["handoff"]["agent_to"], "Codex")
            topics = [m["topic"] for m in claimed["related_memories"]]
            self.assertIn("编码坑", topics)

            again = server.tool_handoff_claim({"repo": repo, "branch": "main"})
            self.assertFalse(again["found"])

    def test_memory_search_scopes_and_chinese_payload_over_protocol(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = str(Path(tmp) / "proj")
            responses = _run_protocol(tmp, [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "memory_save",
                    "arguments": {"content": "跨家交接要带 verify 命令", "topic": "交接约定", "repo": repo},
                }},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "memory_search",
                    "arguments": {"query": "交接", "repo": repo},
                }},
            ])
            search_payload = json.loads(responses[1]["result"]["content"][0]["text"])
            self.assertEqual(len(search_payload["results"]), 1)
            self.assertEqual(search_payload["results"][0]["topic"], "交接约定")


class ActivityAndOverviewToolTests(unittest.TestCase):
    def _server(self, tmp: str) -> mcp_server.McpServer:
        server = mcp_server.McpServer(tmp)
        server.repo_scanner = lambda data_dir: {"repos": [], "truncated": False}
        return server

    def test_activity_log_normalizes_kind_and_rejects_commit(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = self._server(tmp)
            repo = str(Path(tmp) / "proj")
            result = server.tool_activity_log({"repo": repo, "summary": "wired the journal", "kind": "decision"})
            self.assertGreater(result["activity_id"], 0)
            server.tool_activity_log({"repo": repo, "summary": "x", "kind": "commit"})  # machine-only kind
            server.tool_activity_log({"repo": repo, "summary": "y", "kind": "bogus"})
            rows = server.store.recent_activities(repo_key=result["repo_key"], limit=10)
            self.assertEqual([r["kind"] for r in rows], ["progress", "progress", "decision"])
            self.assertTrue(all(r["source"] == "agent" for r in rows))

    def test_overview_sorts_by_recency_and_does_not_consume_handoffs(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = self._server(tmp)
            repo_a = str(Path(tmp) / "alpha")
            repo_b = str(Path(tmp) / "beta")
            now = time.time()
            key_a = storage.normalize_repo_key(repo_a)
            key_b = storage.normalize_repo_key(repo_b)
            server.store.log_activity(repo_key=key_a, summary="older work", now_ts=now - 3600)
            server.store.log_activity(repo_key=key_b, summary="newest work", now_ts=now - 60)
            server.tool_handoff_save({
                "repo": repo_a, "branch": "main", "goal": "finish overview",
                "blockers": "waiting for review",
            })

            result = server.tool_work_overview({})
            self.assertEqual([r["repo_key"] for r in result["repos"]][:1], [key_b])
            by_key = {r["repo_key"]: r for r in result["repos"]}
            self.assertIsNotNone(by_key[key_a]["open_handoff"])
            self.assertEqual(by_key[key_a]["open_handoff"]["goal"], "finish overview")
            issues = {(i["origin"], i["repo_key"]) for i in result["open_issues"]}
            self.assertIn(("handoff", key_a), issues)

            # The overview must not consume the handoff: it is still claimable.
            claimed = server.tool_handoff_claim({"repo": repo_a, "branch": "main"})
            self.assertTrue(claimed["found"])

    def test_overview_blocker_activities_and_window_filtering(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = self._server(tmp)
            key = storage.normalize_repo_key(str(Path(tmp) / "proj"))
            now = time.time()
            server.store.log_activity(repo_key=key, summary="stuck on auth", kind="blocker", now_ts=now - 60)
            server.store.log_activity(repo_key=key, summary="ancient", now_ts=now - 20 * 86400)

            result = server.tool_work_overview({"days": 7})
            self.assertEqual(len(result["repos"]), 1)
            self.assertEqual(len(result["repos"][0]["recent"]), 1)  # the ancient row is outside the window
            self.assertEqual(
                [(i["origin"], i["text"]) for i in result["open_issues"]],
                [("activity", "stuck on auth")],
            )

    def test_overview_merges_scanned_repos_not_in_journal(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            key = storage.normalize_repo_key(str(Path(tmp) / "known"))
            server.store.log_activity(repo_key=key, summary="tracked work")
            server.repo_scanner = lambda data_dir: {
                "repos": [
                    {"path": "C:/x/known", "repo_key": key, "last_commit_ts": 1.0, "last_commit_subject": "dup"},
                    {"path": "C:/x/fresh", "repo_key": "c:/x/fresh", "last_commit_ts": 2.0, "last_commit_subject": "init"},
                ],
                "truncated": True,
            }
            result = server.tool_work_overview({})
            self.assertEqual([r["path"] for r in result["scanned_repos"]], ["C:/x/fresh"])
            self.assertTrue(result["scan_truncated"])

            result = server.tool_work_overview({"include_scan": False})
            self.assertEqual(result["scanned_repos"], [])

    def test_claim_returns_recent_activities(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = self._server(tmp)
            repo = str(Path(tmp) / "proj")
            server.tool_activity_log({"repo": repo, "summary": "built the schema"})
            server.tool_handoff_save({"repo": repo, "branch": "main", "goal": "ship it"})
            claimed = server.tool_handoff_claim({"repo": repo, "branch": "main"})
            self.assertTrue(claimed["found"])
            self.assertEqual(
                [a["summary"] for a in claimed["recent_activities"]], ["built the schema"]
            )


class NotifyAndSoundToolTests(unittest.TestCase):
    def test_notify_routes_title_message_and_optional_sound(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            sent: list[tuple[str, str]] = []
            played: list[str] = []
            server.notifier = lambda title, message: (
                sent.append((title, message)) or {"ok": True, "backend": "fake", "error": None}
            )
            server.sound_player = lambda kind, volume=100: (
                played.append((kind, volume)) or {"ok": True, "backend": "fake", "error": None}
            )

            result = server.tool_notify({"title": "任务完成", "message": "storage 层 51 测试全过"})
            self.assertTrue(result["ok"])
            self.assertEqual(sent, [("任务完成", "storage 层 51 测试全过")])
            self.assertEqual(played, [])  # sound not requested

            result = server.tool_notify({"title": "t", "message": "m", "sound": True})
            self.assertEqual(played, [("info", 100)])
            self.assertTrue(result["sound"]["ok"])

            server.tool_notify({"title": "t", "message": "m", "sound": True, "kind": "warning"})
            self.assertEqual(played, [("info", 100), ("warning", 100)])  # kind routes to the chime

            server.tool_notify({"title": "t", "message": "m", "kind": "error"})
            self.assertEqual(len(played), 2)  # kind without sound stays silent

    def test_play_sound_normalizes_kind(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            played: list[str] = []
            server.sound_player = lambda kind, volume=100: (
                played.append((kind, volume)) or {"ok": True, "backend": "fake", "error": None}
            )
            server.tool_play_sound({"kind": "error"})
            server.tool_play_sound({})
            self.assertEqual(played, [("error", 100), ("info", 100)])

    def test_configured_sound_volume_reaches_the_player(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            played: list[tuple[str, int]] = []
            server.sound_player = lambda kind, volume=100: (
                played.append((kind, volume)) or {"ok": True, "backend": "fake", "error": None}
            )
            settings = Path(tmp) / "settings.json"

            settings.write_text(
                json.dumps({"sound_volume": {"warning": 30, "error": 70}}), encoding="utf-8"
            )
            server.tool_play_sound({"kind": "warning"})
            server.tool_play_sound({"kind": "info"})  # unlisted kind keeps the default

            # The volume is re-read per call: a live edit takes effect immediately.
            settings.write_text(json.dumps({"sound_volume": 25}), encoding="utf-8")
            server.tool_play_sound({"kind": "error"})

            self.assertEqual(played, [("warning", 30), ("info", 100), ("error", 25)])

    def test_notify_backend_failure_is_a_tool_result_not_a_crash(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            server = mcp_server.McpServer(tmp)
            server.notifier = lambda title, message: {"ok": False, "backend": "none", "error": "no backend"}
            response = server.handle({
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "notify", "arguments": {"title": "t", "message": "m"}},
            })
            self.assertFalse(response["result"]["isError"])  # tool ran; failure is in the payload
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "no backend")


if __name__ == "__main__":
    unittest.main()
