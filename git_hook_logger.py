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


# Hook names the global hooks dir delegates to each repo's own `.git/hooks/`.
# core.hooksPath replaces the per-repo dir entirely, so every common hook type
# needs a forwarding stub or repos with their own hooks would silently lose them.
_DELEGATED_HOOKS: tuple[str, ...] = (
    "pre-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-push", "post-checkout", "post-merge", "pre-rebase", "post-rewrite",
)


def _delegate_script(name: str, *, logger_line: str | None) -> str:
    """Build one global-hooks-dir script: optional journal line, then delegate."""
    lines = [
        "#!/bin/sh",
        f"{HOOK_MARKER} (global hooksPath delegate)",
    ]
    if logger_line:
        lines.append(logger_line)
    lines += [
        # --git-dir, not --git-path hooks: the latter resolves through
        # core.hooksPath and would point the delegate back at itself.
        f'repo_hook="$(git rev-parse --git-dir)/hooks/{name}"',
        'if [ -f "$repo_hook" ]; then',
        '  sh "$repo_hook" "$@"',
        "  exit $?",  # blocking hooks (pre-commit, pre-push) must keep their veto
        "fi",
        "exit 0",
    ]
    return "\n".join(lines) + "\n"


def install_global_hooks(
    data_dir: str | Path | None = None,
    *,
    encoding: str = "utf-8",
) -> dict[str, object]:
    """Point git's global `core.hooksPath` at a QuotaHUD-managed delegating hooks dir.

    One command covers every repo on the machine, present and future: the
    post-commit stub journals the commit, and every stub forwards to the
    repo's own `.git/hooks/<name>` so per-repo hooks keep working. The dir
    lives under `data/` (gitignored), so the machine-local paths it embeds
    never reach the public repo (INV-04).

    Returns:
        ``{"ok": True, "status": "global-hooks-installed", "hooks_path": str,
        "delegated": [...]}`` or ``{"ok": False, "error": str}``.
    """
    base = _DATA_DIR if data_dir is None else Path(data_dir)
    hooks_dir = base / "githooks"
    logger = Path(__file__).resolve()
    logger_line = (
        f'"{Path(sys.executable).as_posix()}" "{logger.as_posix()}" '
        f'"{base.as_posix()}" >/dev/null 2>&1 || true'
    )
    try:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        for name in _DELEGATED_HOOKS:
            script = _delegate_script(
                name, logger_line=logger_line if name == "post-commit" else None
            )
            path = hooks_dir / name
            path.write_text(script, encoding=encoding, newline="\n")
            path.chmod(0o755)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    kwargs: dict[str, object] = {
        "capture_output": True, "text": True, "encoding": encoding,
        "errors": "replace", "timeout": 10.0,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            ["git", "config", "--global", "core.hooksPath", hooks_dir.as_posix()], **kwargs
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "").strip()[:400]}
    return {
        "ok": True,
        "status": "global-hooks-installed",
        "hooks_path": str(hooks_dir),
        "delegated": list(_DELEGATED_HOOKS),
    }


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


def main(argv: list[str] | None = None) -> int:
    """Hook entrypoint: log the commit from cwd, never fail the commit.

    Args:
        argv: Optional CLI args; args[0] may name the data directory (the
            global hooks dir passes it explicitly).
    """
    args = sys.argv[1:] if argv is None else argv
    data_dir = args[0] if args else None
    try:
        log_current_commit(Path.cwd(), data_dir)
    except Exception:  # a broken journal must never break a commit
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
