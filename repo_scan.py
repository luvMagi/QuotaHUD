"""On-demand scan of configured repo roots for git repositories (local-only).

`data/settings.json` may name one or more roots under ``repos_roots`` (a string
or a list of strings). Each root is walked at most two levels deep (matching a
`repo/<group>/<project>` layout) and every git repository found reports its
last commit. The scan runs only when `work_overview` asks for it -- there is no
background polling (INV-01) and nothing here talks to any vendor.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import storage

SCAN_DEPTH = 2
PER_REPO_TIMEOUT = 5.0
TOTAL_BUDGET_SECS = 30.0


def load_repos_roots(data_dir: str | Path, *, encoding: str = "utf-8") -> list[Path]:
    """Read ``repos_roots`` from ``data/settings.json`` (string or list of strings)."""
    settings_path = Path(data_dir) / "settings.json"
    try:
        raw = json.loads(settings_path.read_text(encoding=encoding))
    except (OSError, json.JSONDecodeError):
        return []
    value = raw.get("repos_roots") if isinstance(raw, dict) else None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [Path(item) for item in value if isinstance(item, str) and item.strip()]


def _git_dirs(root: Path, depth: int) -> list[Path]:
    """Collect directories containing `.git` under root, at most `depth` levels down."""
    found: list[Path] = []
    try:
        if (root / ".git").exists():
            return [root]
        if depth <= 0:
            return []
        for child in sorted(root.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                found.extend(_git_dirs(child, depth - 1))
    except OSError:
        pass
    return found


def last_commit(repo: Path, *, encoding: str = "utf-8") -> tuple[float, str] | None:
    """Return `(commit unix time, subject)` of a repo's newest commit, or None."""
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "encoding": encoding,
        "errors": "replace",
        "timeout": PER_REPO_TIMEOUT,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "log", "-1", "--format=%ct%n%s"], **kwargs
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    lines = (proc.stdout or "").splitlines()
    if not lines:
        return None
    try:
        ts = float(lines[0].strip())
    except ValueError:
        return None
    subject = lines[1].strip() if len(lines) > 1 else ""
    return ts, subject


def scan_repos(data_dir: str | Path, *, encoding: str = "utf-8") -> dict[str, Any]:
    """Scan every configured root and report each git repo's last commit.

    Returns:
        ``{"repos": [{path, repo_key, last_commit_ts, last_commit_subject}],
        "truncated": bool}`` -- `truncated` is True when the total time budget
        ran out before every repo was probed.
    """
    started = time.monotonic()
    repos: list[dict[str, Any]] = []
    truncated = False
    for root in load_repos_roots(data_dir, encoding=encoding):
        for repo in _git_dirs(root, SCAN_DEPTH):
            if time.monotonic() - started > TOTAL_BUDGET_SECS:
                truncated = True
                break
            commit = last_commit(repo, encoding=encoding)
            entry: dict[str, Any] = {
                "path": str(repo),
                "repo_key": storage.normalize_repo_key(repo),
                "last_commit_ts": commit[0] if commit else None,
                "last_commit_subject": commit[1] if commit else "",
            }
            repos.append(entry)
        if truncated:
            break
    repos.sort(key=lambda r: r["last_commit_ts"] or 0.0, reverse=True)
    return {"repos": repos, "truncated": truncated}
