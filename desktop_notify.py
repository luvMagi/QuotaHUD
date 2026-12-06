"""Cross-platform desktop notification and sound helpers (Windows + Linux, stdlib only).

Windows: toast via the WinRT projection in Windows PowerShell 5.1 (no modules),
sound via the bundled `sounds/*.wav` chimes played with the stdlib `winsound`
(system beeps only as a fallback -- the OS sounds are shared with every other
app and get confused with them). Linux: `notify-send` and
`paplay`/`canberra-gtk-play` when present, preferring the same bundled chimes.
Every function degrades to a structured error result instead of raising, so
MCP tool calls never crash on a machine without a notification backend.

Kind semantics (shared with the MCP tool descriptions): `info` = a task
finished / routine FYI, `warning` = the user must make a choice, `error` =
something failed and needs a human. Regenerate the chimes with
`python tools/make_sounds.py`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SOUND_KINDS = ("info", "warning", "error")

_SOUNDS_DIR = Path(__file__).resolve().parent / "sounds"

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


def _bundled_wav(kind: str) -> Path:
    """Path of the bundled chime for a sound kind (existence not guaranteed)."""
    return _SOUNDS_DIR / f"{kind}.wav"


def play_sound(kind: str = "info", *, encoding: str = "utf-8") -> dict[str, object]:
    """Play a short attention chime.

    Prefers the bundled QuotaHUD chime for the kind so the sound is never
    confused with OS system sounds; falls back to system beeps/sounds only
    when the bundled file is missing.

    Args:
        kind: ``info`` (task done / FYI), ``warning`` (user must choose),
            or ``error`` (failure needs a human).
        encoding: Encoding for Linux backend subprocess streams.

    Returns:
        ``{"ok": bool, "backend": str, "error": str | None}``.
    """
    if kind not in SOUND_KINDS:
        kind = "info"
    wav = _bundled_wav(kind)

    if sys.platform == "win32":
        import winsound

        if wav.is_file():
            try:
                winsound.PlaySound(
                    str(wav),
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
            except RuntimeError as exc:
                return {"ok": False, "backend": "winsound-wav", "error": str(exc)}
            return {"ok": True, "backend": "winsound-wav", "error": None}

        beeps = {
            "info": winsound.MB_ICONASTERISK,
            "warning": winsound.MB_ICONEXCLAMATION,
            "error": winsound.MB_ICONHAND,
        }
        try:
            winsound.MessageBeep(beeps[kind])
        except RuntimeError as exc:
            return {"ok": False, "backend": "winsound-beep", "error": str(exc)}
        return {"ok": True, "backend": "winsound-beep", "error": None}

    freedesktop = {
        "info": "/usr/share/sounds/freedesktop/stereo/complete.oga",
        "warning": "/usr/share/sounds/freedesktop/stereo/dialog-warning.oga",
        "error": "/usr/share/sounds/freedesktop/stereo/dialog-error.oga",
    }
    if shutil.which("paplay"):
        for candidate in (str(wav), freedesktop[kind]):
            if not os.path.isfile(candidate):
                continue
            try:
                proc = _run(["paplay", candidate], encoding=encoding)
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
