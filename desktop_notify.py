"""Cross-platform desktop notification and sound helpers (Windows + Linux, stdlib only).

Windows: toast via the WinRT projection in Windows PowerShell 5.1 (no modules),
sound via the stdlib `winsound` beeps. Linux: `notify-send` and
`paplay`/`canberra-gtk-play` when present. Every function degrades to a
structured error result instead of raising, so MCP tool calls never crash
on a machine without a notification backend.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

SOUND_KINDS = ("info", "warning", "error")

# The toast payload travels via environment variables, never string
# interpolation, so arbitrary titles/messages cannot inject PowerShell.
_PS_TOAST_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
    "ContentType = WindowsRuntime] | Out-Null; "
    "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
    "$x = $t.GetElementsByTagName('text'); "
    "$x.Item(0).AppendChild($t.CreateTextNode($env:QUOTAHUD_TITLE)) | Out-Null; "
    "$x.Item(1).AppendChild($t.CreateTextNode($env:QUOTAHUD_MESSAGE)) | Out-Null; "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
    "'QuotaHUD').Show($toast)"
)


def _run(args: list[str], *, env: dict[str, str] | None = None, encoding: str = "utf-8") -> subprocess.CompletedProcess:
    """Run a short notification backend command without a console window."""
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "encoding": encoding,
        "timeout": 15.0,
    }
    if env is not None:
        kwargs["env"] = env
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(args, **kwargs)


def send_notification(title: str, message: str, *, encoding: str = "utf-8") -> dict[str, object]:
    """Show a desktop notification.

    Args:
        title: Notification headline.
        message: Notification body.
        encoding: Encoding for the backend subprocess streams.

    Returns:
        ``{"ok": bool, "backend": str, "error": str | None}``.
    """
    if sys.platform == "win32":
        env = dict(os.environ)
        env["QUOTAHUD_TITLE"] = title
        env["QUOTAHUD_MESSAGE"] = message
        try:
            proc = _run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_TOAST_SCRIPT],
                env=env,
                encoding=encoding,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "backend": "powershell-toast", "error": str(exc)}
        if proc.returncode != 0:
            return {"ok": False, "backend": "powershell-toast", "error": (proc.stderr or "").strip()[:400]}
        return {"ok": True, "backend": "powershell-toast", "error": None}

    if shutil.which("notify-send"):
        try:
            proc = _run(["notify-send", "--app-name=QuotaHUD", title, message], encoding=encoding)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "backend": "notify-send", "error": str(exc)}
        if proc.returncode != 0:
            return {"ok": False, "backend": "notify-send", "error": (proc.stderr or "").strip()[:400]}
        return {"ok": True, "backend": "notify-send", "error": None}

    return {"ok": False, "backend": "none", "error": "no notification backend available"}


def play_sound(kind: str = "info", *, encoding: str = "utf-8") -> dict[str, object]:
    """Play a short attention sound.

    Args:
        kind: One of ``info`` / ``warning`` / ``error``.
        encoding: Encoding for Linux backend subprocess streams.

    Returns:
        ``{"ok": bool, "backend": str, "error": str | None}``.
    """
    if kind not in SOUND_KINDS:
        kind = "info"

    if sys.platform == "win32":
        import winsound

        beeps = {
            "info": winsound.MB_ICONASTERISK,
            "warning": winsound.MB_ICONEXCLAMATION,
            "error": winsound.MB_ICONHAND,
        }
        try:
            winsound.MessageBeep(beeps[kind])
        except RuntimeError as exc:
            return {"ok": False, "backend": "winsound", "error": str(exc)}
        return {"ok": True, "backend": "winsound", "error": None}

    freedesktop = {
        "info": "/usr/share/sounds/freedesktop/stereo/complete.oga",
        "warning": "/usr/share/sounds/freedesktop/stereo/dialog-warning.oga",
        "error": "/usr/share/sounds/freedesktop/stereo/dialog-error.oga",
    }
    if shutil.which("paplay") and os.path.isfile(freedesktop[kind]):
        try:
            proc = _run(["paplay", freedesktop[kind]], encoding=encoding)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "backend": "paplay", "error": str(exc)}
        if proc.returncode == 0:
            return {"ok": True, "backend": "paplay", "error": None}
    if shutil.which("canberra-gtk-play"):
        names = {"info": "complete", "warning": "dialog-warning", "error": "dialog-error"}
        try:
            proc = _run(["canberra-gtk-play", "-i", names[kind]], encoding=encoding)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "backend": "canberra-gtk-play", "error": str(exc)}
        if proc.returncode == 0:
            return {"ok": True, "backend": "canberra-gtk-play", "error": None}

    return {"ok": False, "backend": "none", "error": "no sound backend available"}
