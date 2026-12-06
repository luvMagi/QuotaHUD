"""Unit tests for the unified SQLite storage layer (schema, migration, handoffs, memories)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage  # noqa: E402


def _event(key: str, ts: float, agent: str = "Claude", total: int = 100) -> dict[str, object]:
    """Build a minimal normalized token event record."""
    return {
        "key": key, "ts": ts, "iso": "2026-12-06T00:00:00+00:00", "date": "2026-12-06",
        "hour": 0, "agent": agent, "model": "m", "input_tokens": 10,
        "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 90,
        "reasoning_tokens": 0, "non_cache_tokens": total, "total_tokens": total,
    }


def _snapshot(ts: float, agent: str = "Claude") -> dict[str, object]:
    """Build a minimal quota snapshot record."""
    return {
        "ts": ts, "iso": "2026-12-06T00:00:00+00:00", "date": "2026-12-06", "hour": 0,
        "agent": agent, "source": "test", "used_5h": 10.0, "resets_5h": ts + 3600,
        "used_7d": 20.0, "resets_7d": ts + 86400,
    }


class SchemaAndDedupTests(unittest.TestCase):
    def test_fresh_database_inserts_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            self.assertTrue(store.db_path.is_file())

            self.assertEqual(store.insert_token_events([_event("a", 1.0), _event("b", 2.0)]), 2)
            self.assertEqual(store.insert_token_events([_event("a", 1.0), _event("c", 3.0)]), 1)
            self.assertEqual({e["key"] for e in store.load_token_events()}, {"a", "b", "c"})

            self.assertEqual(store.insert_quota_snapshots([_snapshot(1.0), _snapshot(1.0)]), 1)
            self.assertEqual(store.insert_quota_snapshots([_snapshot(1.0), _snapshot(2.0)]), 1)
            self.assertEqual(len(store.load_quota_snapshots()), 2)

            store.set_ingest_mtimes({"f1": 10, "f2": 20})
            store.set_ingest_mtimes({"f1": 11})
            self.assertEqual(store.ingest_mtimes(), {"f1": 11, "f2": 20})

            store.set_state("k", "v1", now_ts=100.0)
            store.set_state("k", "v2", now_ts=200.0)
            self.assertEqual(store.get_state("k"), ("v2", 200.0))
            self.assertIsNone(store.get_state("missing"))


class LegacyMigrationTests(unittest.TestCase):
    def test_one_time_idempotent_import_of_legacy_files(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data_dir = Path(tmp)
            events = [_event("e1", 1.0), _event("e2", 2.0), _event("e1", 1.0)]  # dup key on disk
            (data_dir / "token_events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
            )
            snaps = [_snapshot(1.0, "Claude"), _snapshot(1.0, "Codex")]
            (data_dir / "quota_snapshots.jsonl").write_text(
                "\n".join(json.dumps(s) for s in snaps) + "\n", encoding="utf-8"
            )
            (data_dir / "ingest_state.json").write_text(
                json.dumps({"updated_at": 1.0, "files": {"x": 42}}), encoding="utf-8"
            )
            snapshot_payload = {"saved_at": 123.0, "items": []}
            (data_dir / "last_snapshot.json").write_text(
                json.dumps(snapshot_payload), encoding="utf-8"
            )

            store = storage.Storage(data_dir)
            report = store.migration_report
            self.assertEqual(report["imported_token_events"], 2)
            self.assertEqual(report["imported_quota_snapshots"], 2)
            self.assertEqual(report["imported_ingest_cursor"], 1)
            self.assertTrue(report["imported_last_snapshot"])

            state = store.get_state("last_snapshot")
            self.assertIsNotNone(state)
            self.assertEqual(json.loads(state[0]), snapshot_payload)

            # Legacy files are untouched on disk.
            self.assertTrue((data_dir / "token_events.jsonl").is_file())
            self.assertTrue((data_dir / "quota_snapshots.jsonl").is_file())

            # A second open of the same database must not re-import anything.
            store.close()
            second = storage.Storage(data_dir)
            self.assertEqual(second.migration_report, {})
            self.assertEqual(len(second.load_token_events()), 2)
            second.close()


class RepoKeyTests(unittest.TestCase):
    def test_git_origin_https_and_ssh_normalize_to_same_key(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            for name, url in (
                ("a", "https://github.com/LuvMagi/QuotaHUD.git"),
                ("b", "git@github.com:luvmagi/quotahud.git"),
                ("c", "ssh://git@github.com/Luvmagi/QuotaHUD"),
            ):
                git_dir = root / name / ".git"
                git_dir.mkdir(parents=True)
                (git_dir / "config").write_text(
                    f'[remote "origin"]\n\turl = {url}\n', encoding="utf-8"
                )
            keys = {storage.normalize_repo_key(root / n) for n in ("a", "b", "c")}
            self.assertEqual(keys, {"github.com/luvmagi/quotahud"})

    def test_git_climb_from_subdirectory(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            git_dir = root / "repo" / ".git"
            git_dir.mkdir(parents=True)
            (git_dir / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/o/r.git\n', encoding="utf-8"
            )
            sub = root / "repo" / "src" / "deep"
            sub.mkdir(parents=True)
            self.assertEqual(storage.normalize_repo_key(sub), "github.com/o/r")

    def test_wsl_and_windows_paths_fold_to_same_key(self) -> None:
        self.assertEqual(
            storage.normalize_repo_key("/mnt/c/Users/Dev/Work"),
            storage.normalize_repo_key("C:\\Users\\Dev\\Work"),
        )
        self.assertEqual(storage.normalize_repo_key("/mnt/c/Users/Dev/Work"), "c:/users/dev/work")

    def test_nonexistent_or_odd_paths_never_raise(self) -> None:
        self.assertIsInstance(storage.normalize_repo_key(""), str)
        self.assertIsInstance(storage.normalize_repo_key("Z:\\no\\such\\dir"), str)
        self.assertIsInstance(storage.normalize_repo_key("relative/only"), str)


class HandoffLifecycleTests(unittest.TestCase):
    def test_save_expires_previous_open_and_claim_marks_claimed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            first = store.save_handoff(
                repo_key="github.com/o/r", branch="main", goal="first", now_ts=100.0
            )
            second = store.save_handoff(
                repo_key="github.com/o/r", branch="main", goal="second", now_ts=200.0
            )
            self.assertNotEqual(first, second)

            claimed = store.claim_handoff(
                repo_key="github.com/o/r", branch="main", agent_to="Codex", now_ts=300.0
            )
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["goal"], "second")
            self.assertEqual(claimed["status"], "claimed")
            self.assertEqual(claimed["agent_to"], "Codex")

            # The first handoff was expired by the second save; nothing open remains.
            self.assertIsNone(store.claim_handoff(repo_key="github.com/o/r", branch="main"))

    def test_claim_without_branch_and_empty_repo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            self.assertIsNone(store.claim_handoff(repo_key="github.com/none/none"))
            store.save_handoff(repo_key="github.com/o/r", branch="dev", goal="g", now_ts=1.0)
            claimed = store.claim_handoff(repo_key="github.com/o/r")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["branch"], "dev")


class MemoryTests(unittest.TestCase):
    def test_search_hits_english_and_chinese_and_respects_repo_scope(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            store.save_memory(content="WAL sidecar files locked by antivirus", topic="sqlite pitfall")
            store.save_memory(content="数据库踩坑：杀毒软件锁 WAL 侧车文件", topic="环境坑", repo_key="github.com/o/r")
            store.save_memory(content="unrelated other-repo note", topic="other", repo_key="github.com/x/y")

            hits_en = store.search_memories("antivirus", repo_key="github.com/o/r")
            self.assertEqual(len(hits_en), 1)

            hits_zh = store.search_memories("踩坑", repo_key="github.com/o/r")
            self.assertEqual(len(hits_zh), 1)
            self.assertEqual(hits_zh[0]["topic"], "环境坑")

            # Another repo's scoped memory must not leak in.
            all_hits = store.search_memories("note", repo_key="github.com/o/r")
            self.assertEqual(all_hits, [])

    def test_ttl_purges_only_unpinned_expired_memories(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            old = 1_000_000.0
            store.save_memory(content="old unpinned", topic="t1", now_ts=old)
            store.save_memory(content="old pinned", topic="t2", pinned=True, now_ts=old)
            store.save_memory(content="fresh", topic="t3", now_ts=old + storage.MEMORY_TTL_SECS)

            purged = store.purge_expired_memories(now_ts=old + storage.MEMORY_TTL_SECS + 1)
            self.assertEqual(purged, 1)
            topics = {m["topic"] for m in store.recent_memories(repo_key="", limit=10)}
            self.assertEqual(topics, {"t2", "t3"})


class WalConcurrencyTests(unittest.TestCase):
    def test_second_process_writes_while_this_process_reads(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            store.insert_token_events([_event("local", 1.0)])

            child_code = (
                "import sys; sys.path.insert(0, sys.argv[1])\n"
                "import storage\n"
                "store = storage.Storage(sys.argv[2])\n"
                "n = store.insert_token_events([{'key': 'child-%d' % i, 'ts': float(i),\n"
                "  'iso': 'x', 'date': 'd', 'hour': 0, 'agent': 'Codex', 'model': 'm',\n"
                "  'input_tokens': 1, 'cache_read_tokens': 0, 'cache_write_tokens': 0,\n"
                "  'output_tokens': 1, 'reasoning_tokens': 0, 'non_cache_tokens': 2,\n"
                "  'total_tokens': 2} for i in range(200)])\n"
                "print(n)\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", child_code, str(ROOT), tmp],
                stdin=subprocess.DEVNULL,  # pytest's captured stdio handle is invalid on Windows
                capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "200")

            events = store.load_token_events()
            self.assertEqual(len(events), 201)


class ActivityJournalTests(unittest.TestCase):
    def test_log_and_recent_with_window(self) -> None:
        import time

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            try:
                now = time.time()
                store.log_activity(repo_key="k", summary="old", now_ts=now - 10 * 86400)
                store.log_activity(repo_key="k", summary="new", kind="decision", now_ts=now)
                store.log_activity(repo_key="other", summary="elsewhere", now_ts=now)

                rows = store.recent_activities(repo_key="k", limit=10)
                self.assertEqual([r["summary"] for r in rows], ["new", "old"])
                windowed = store.recent_activities(repo_key="k", limit=10, since_ts=now - 86400)
                self.assertEqual([r["summary"] for r in windowed], ["new"])
            finally:
                store.close()

    def test_ttl_purges_entries_older_than_30_days(self) -> None:
        import time

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            try:
                now = time.time()
                store.log_activity(repo_key="k", summary="stale", now_ts=now - 31 * 86400)
                store.log_activity(repo_key="k", summary="fresh", now_ts=now)  # write triggers purge
                rows = store.recent_activities(repo_key="k", limit=10)
                self.assertEqual([r["summary"] for r in rows], ["fresh"])
            finally:
                store.close()

    def test_commit_ref_deduplicates_per_repo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            try:
                first = store.log_activity(
                    repo_key="k", summary="feat: x", kind="commit", ref="abc123", source="git-hook"
                )
                dup = store.log_activity(
                    repo_key="k", summary="feat: x", kind="commit", ref="abc123", source="scan"
                )
                other_repo = store.log_activity(
                    repo_key="k2", summary="feat: x", kind="commit", ref="abc123", source="git-hook"
                )
                self.assertGreater(first, 0)
                self.assertEqual(dup, 0)
                self.assertGreater(other_repo, 0)
                # Empty refs (agent entries) must never collide with each other.
                self.assertGreater(store.log_activity(repo_key="k", summary="a"), 0)
                self.assertGreater(store.log_activity(repo_key="k", summary="b"), 0)
            finally:
                store.close()

    def test_activity_repos_groups_and_sorts(self) -> None:
        import time

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            try:
                now = time.time()
                store.log_activity(repo_key="a", summary="1", now_ts=now - 300)
                store.log_activity(repo_key="a", summary="2", now_ts=now - 200)
                store.log_activity(repo_key="b", summary="3", now_ts=now - 100)
                rows = store.activity_repos(since_ts=now - 86400)
                self.assertEqual([r["repo_key"] for r in rows], ["b", "a"])
                self.assertEqual(rows[1]["entries"], 2)
            finally:
                store.close()

    def test_open_handoffs_listing_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = storage.Storage(tmp)
            try:
                store.save_handoff(repo_key="a", branch="main", goal="g1")
                store.save_handoff(repo_key="b", branch="main", goal="g2")
                listed = store.open_handoffs()
                self.assertEqual({h["repo_key"] for h in listed}, {"a", "b"})
                self.assertEqual(len(store.open_handoffs(repo_key="a")), 1)
                # Listing kept them open and claimable.
                self.assertIsNotNone(store.claim_handoff(repo_key="a", branch="main"))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
