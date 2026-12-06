"""Live-fire tests for the git post-commit hook and the repos_roots scan (need git)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import git_hook_logger  # noqa: E402
import repo_scan  # noqa: E402
import storage  # noqa: E402

GIT = shutil.which("git")


def _git(args: list[str], cwd: Path) -> None:
    """Run a git command in a test repo, raising on failure."""
    subprocess.run(
        ["git", *args], cwd=str(cwd), check=True,
        capture_output=True, text=True, encoding="utf-8",
    )


def _make_repo(base: Path, name: str, *, commit: bool = True) -> Path:
    """Create a disposable git repo with local identity and optionally one commit."""
    repo = base / name
    repo.mkdir(parents=True)
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test"], repo)
    if commit:
        (repo / "readme.txt").write_text("hello\n", encoding="utf-8")
        _git(["add", "."], repo)
        _git(["commit", "-q", "-m", f"init {name}"], repo)
    return repo


@unittest.skipUnless(GIT, "git is required for these tests")
class GitHookLoggerTests(unittest.TestCase):
    def test_log_current_commit_records_subject_hash_and_branch(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            repo = _make_repo(base, "proj")
            data_dir = base / "data"

            first = git_hook_logger.log_current_commit(repo, data_dir)
            self.assertGreater(first, 0)
            dup = git_hook_logger.log_current_commit(repo, data_dir)
            self.assertEqual(dup, 0)  # same HEAD commit: deduplicated by ref

            store = storage.get_storage(data_dir)
            try:
                rows = store.recent_activities(repo_key=storage.normalize_repo_key(repo), limit=5)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["summary"], "init proj")
                self.assertEqual(rows[0]["kind"], "commit")
                self.assertEqual(rows[0]["source"], "git-hook")
                self.assertTrue(rows[0]["ref"])
                self.assertIn(rows[0]["branch"], ("main", "master"))
            finally:
                storage.close_storage(data_dir)

    def test_logger_is_silent_outside_a_repo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            self.assertEqual(git_hook_logger.log_current_commit(plain, Path(tmp) / "data"), -1)


@unittest.skipUnless(GIT, "git is required for these tests")
class HookInstallerTests(unittest.TestCase):
    def test_install_create_append_and_idempotence(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            fresh = _make_repo(base, "fresh", commit=False)
            result = git_hook_logger.install_hook(fresh)
            self.assertEqual(result["status"], "installed")
            hook = fresh / ".git" / "hooks" / "post-commit"
            self.assertIn(git_hook_logger.HOOK_MARKER, hook.read_text(encoding="utf-8"))

            again = git_hook_logger.install_hook(fresh)
            self.assertEqual(again["status"], "already-installed")
            self.assertEqual(
                hook.read_text(encoding="utf-8").count(git_hook_logger.HOOK_MARKER), 1
            )

            occupied = _make_repo(base, "occupied", commit=False)
            existing = occupied / ".git" / "hooks" / "post-commit"
            existing.write_text("#!/bin/sh\necho preexisting\n", encoding="utf-8", newline="\n")
            result = git_hook_logger.install_hook(occupied)
            self.assertEqual(result["status"], "appended")
            content = existing.read_text(encoding="utf-8")
            self.assertIn("echo preexisting", content)  # the original hook survives
            self.assertIn(git_hook_logger.HOOK_MARKER, content)

    def test_install_rejects_non_repo(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = git_hook_logger.install_hook(Path(tmp))
            self.assertFalse(result["ok"])
            self.assertIn("not a git repository", result["error"])


@unittest.skipUnless(GIT, "git is required for these tests")
class RepoScanTests(unittest.TestCase):
    def test_scan_finds_repos_two_levels_deep(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            root = base / "repo"
            _make_repo(root, "direct")
            _make_repo(root / "group", "nested")
            (root / "plain").mkdir(parents=True)  # not a repo: must not appear
            data_dir = base / "data"
            data_dir.mkdir()
            (data_dir / "settings.json").write_text(
                json.dumps({"repos_roots": str(root)}), encoding="utf-8"
            )

            result = repo_scan.scan_repos(data_dir)
            names = {Path(r["path"]).name for r in result["repos"]}
            self.assertEqual(names, {"direct", "nested"})
            self.assertFalse(result["truncated"])
            for entry in result["repos"]:
                self.assertIsInstance(entry["last_commit_ts"], float)
                self.assertTrue(entry["last_commit_subject"].startswith("init"))

    def test_missing_or_bad_setting_scans_nothing(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data_dir = Path(tmp)
            self.assertEqual(repo_scan.scan_repos(data_dir), {"repos": [], "truncated": False})
            (data_dir / "settings.json").write_text(
                json.dumps({"repos_roots": 42}), encoding="utf-8"
            )
            self.assertEqual(repo_scan.load_repos_roots(data_dir), [])


if __name__ == "__main__":
    unittest.main()
