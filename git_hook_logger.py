"""Post-commit activity logger and its installer (the journal's deterministic base).

`install_hook` writes one marker-guarded line into a repo's
`.git/hooks/post-commit`; from then on every commit lands in the activity
journal with no agent or user involvement. The logger half runs inside the
hook, so it must never fail the commit: every error path swallows and exits 0.
Local-only -- no network, no vendor contact, nothing leaves this machine.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import storage

HOOK_MARKER = "# quotahud-activity-hook"
_DATA_DIR = Path(__file__).resolve().parent / "data"


def _git(args: list[str], cwd: Path, *, encoding: str = "utf-8") -> str | None:
    """Run a short git query; return stripped stdout or None on any failure."""
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "encoding": encoding,
        "errors": "replace",
        "timeout": 5.0,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd), **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip()


def log_current_commit(
    repo_path: str | Path,
    data_dir: str | Path | None = None,
    *,
    encoding: str = "utf-8",
) -> int:
    """Record a repo's newest commit in the activity journal.

    Args:
        repo_path: The repository working tree (hooks run with cwd = tree root).
        data_dir: QuotaHUD data directory; defaults to the one next to this file.
        encoding: Encoding for git subprocess output.

    Returns:
        The new activity row id, 0 for a duplicate commit, -1 when git gave
        nothing usable.
    """
    repo = Path(repo_path)
    head = _git(["log", "-1", "--format=%H%n%s%n%ct"], repo, encoding=encoding)
    if not head:
        return -1
    lines = head.splitlines()
    commit_hash = lines[0].strip() if lines else ""
    subject = lines[1].strip() if len(lines) > 1 else ""
    try:
        commit_ts = float(lines[2].strip()) if len(lines) > 2 else None
    except ValueError:
        commit_ts = None
    if not commit_hash:
        return -1
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo, encoding=encoding) or ""
    store = storage.get_storage(_DATA_DIR if data_dir is None else data_dir)
    return store.log_activity(
        repo_key=storage.normalize_repo_key(repo),
        summary=subject,
        kind="commit",
        branch=branch,
        ref=commit_hash,
        source="git-hook",
        now_ts=commit_ts,
    )


def install_hook(repo_path: str | Path, *, encoding: str = "utf-8") -> dict[str, object]:
    """Install the post-commit journal hook into one repository (idempotent).

    Creates `.git/hooks/post-commit` or appends a single marker-guarded line to
    an existing hook; a second install is a no-op. The line carries this
    machine's absolute paths, which is fine: hook files live under `.git/` and
    are never committed (INV-04 holds).

    Returns:
        ``{"ok": bool, "status": "installed"|"appended"|"already-installed",
        "hook": str}`` or ``{"ok": False, "error": str}``.
    """
    repo = Path(repo_path)
    hooks_dir = repo / ".git" / "hooks"
    if not (repo / ".git").exists():
        return {"ok": False, "error": f"not a git repository: {repo}"}
    hook_path = hooks_dir / "post-commit"
    logger = Path(__file__).resolve()
    line = (
        f'"{Path(sys.executable).as_posix()}" "{logger.as_posix()}" '
        f">/dev/null 2>&1 || true  {HOOK_MARKER}"
    )
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        if not hook_path.exists():
            hook_path.write_text(f"#!/bin/sh\n{line}\n", encoding=encoding, newline="\n")
            hook_path.chmod(0o755)
            return {"ok": True, "status": "installed", "hook": str(hook_path)}
        content = hook_path.read_text(encoding=encoding, errors="replace")
        if HOOK_MARKER in content:
            return {"ok": True, "status": "already-installed", "hook": str(hook_path)}
        suffix = "" if content.endswith("\n") else "\n"
        with hook_path.open("a", encoding=encoding, newline="\n") as handle:
            handle.write(f"{suffix}{line}\n")
        return {"ok": True, "status": "appended", "hook": str(hook_path)}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def main() -> int:
    """Hook entrypoint: log the commit from cwd, never fail the commit."""
    try:
        log_current_commit(Path.cwd())
    except Exception:  # a broken journal must never break a commit
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
