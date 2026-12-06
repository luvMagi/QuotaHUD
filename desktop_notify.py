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

import array
import io
import json
import os
import shutil
import subprocess
import sys
import wave
from pathlib import Path

SOUND_KINDS = ("info", "warning", "error")
DEFAULT_VOLUME = 100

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


def load_sound_volume(data_dir: str | Path, kind: str, *, encoding: str = "utf-8") -> int:
    """Read the user's chime volume for a kind from ``data/settings.json``.

    The ``sound_volume`` key may be a single number applied to every kind, or
    a per-kind object such as ``{"info": 60, "warning": 100, "error": 100}``.
    There is deliberately no UI for this yet; the user edits the file.

    Args:
        data_dir: The QuotaHUD ``data/`` directory holding ``settings.json``.
        kind: One of ``SOUND_KINDS``.
        encoding: Encoding used to read the settings file.

    Returns:
        A volume in 0..100; anything missing or unreadable yields 100.
    """
    settings_path = Path(data_dir) / "settings.json"
    try:
        raw = json.loads(settings_path.read_text(encoding=encoding))
    except (OSError, json.JSONDecodeError):
        return DEFAULT_VOLUME
    value = raw.get("sound_volume") if isinstance(raw, dict) else None
    if isinstance(value, dict):
        value = value.get(kind, DEFAULT_VOLUME)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_VOLUME
    return max(0, min(100, int(value)))


def _scaled_wav_bytes(path: Path, volume: int) -> bytes | None:
    """Return the WAV's bytes with 16-bit PCM samples scaled to ``volume``/100.

    Returns None when the file is not plain 16-bit PCM (play it unscaled then).
    """
    with wave.open(str(path), "rb") as src:
        if src.getsampwidth() != 2 or src.getcomptype() != "NONE":
            return None
        params = src.getparams()
        frames = src.readframes(src.getnframes())
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder == "big":
        samples.byteswap()
    factor = volume / 100.0
    scaled = array.array("h", (int(s * factor) for s in samples))
    if sys.byteorder == "big":
        scaled.byteswap()
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as dst:
        dst.setparams(params)
        dst.writeframes(scaled.tobytes())
    return buffer.getvalue()


def play_sound(
    kind: str = "info",
    *,
    volume: int = DEFAULT_VOLUME,
    encoding: str = "utf-8",
) -> dict[str, object]:
    """Play a short attention chime.

    Prefers the bundled QuotaHUD chime for the kind so the sound is never
    confused with OS system sounds; falls back to system beeps/sounds only
    when the bundled file is missing (the beep fallback ignores ``volume``).

    Args:
        kind: ``info`` (task done / FYI), ``warning`` (user must choose),
            or ``error`` (failure needs a human).
        volume: 0..100; 0 skips playback entirely.
        encoding: Encoding for Linux backend subprocess streams.

    Returns:
        ``{"ok": bool, "backend": str, "error": str | None}``.
    """
    if kind not in SOUND_KINDS:
        kind = "info"
    volume = max(0, min(100, int(volume)))
    if volume == 0:
        return {"ok": True, "backend": "muted", "error": None}
    wav = _bundled_wav(kind)

    if sys.platform == "win32":
        import winsound

        if wav.is_file():
            try:
                if volume >= 100:
                    winsound.PlaySound(
                        str(wav),
                        winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                    )
                else:
                    scaled = _scaled_wav_bytes(wav, volume)
                    if scaled is None:
                        winsound.PlaySound(
                            str(wav),
                            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                        )
                    else:
                        # SND_MEMORY cannot combine with SND_ASYNC (winsound
                        # rejects it); the chimes are <1s, blocking is fine.
                        winsound.PlaySound(
                            scaled,
                            winsound.SND_MEMORY | winsound.SND_NODEFAULT,
                        )
            except (RuntimeError, OSError, wave.Error) as exc:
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
        pa_volume = int(65536 * volume / 100)  # paplay's linear scale: 65536 = 100%
        for candidate in (str(wav), freedesktop[kind]):
            if not os.path.isfile(candidate):
                continue
            try:
                proc = _run(["paplay", f"--volume={pa_volume}", candidate], encoding=encoding)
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
