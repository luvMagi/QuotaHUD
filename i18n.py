"""Zero-dependency 4-language i18n loader (`en`, `zh`, `ko`, `ja`) and CJK display-width helpers.

Loads combined UI + character dialogue JSON bundles from `locales/{lang}.json`,
persists user language preference to `data/settings.json`, and provides accurate
East Asian display-column (`wcwidth`-equivalent) padding, truncation, and wrapping
using only Python's standard library (`unicodedata`).
"""
from __future__ import annotations

import json
import locale
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import unicodedata

SUPPORTED_LANGS: tuple[str, ...] = ("en", "zh", "ko", "ja")
DEFAULT_LANG = "en"

LANG_LABELS: dict[str, str] = {
    "en": "EN",
    "zh": "中文",
    "ko": "한국어",
    "ja": "日本語",
}

HTML_LANG_ATTR: dict[str, str] = {
    "en": "en",
    "zh": "zh-CN",
    "ko": "ko",
    "ja": "ja",
}

_LOCALES_DIR = Path(__file__).resolve().parent / "locales"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_NO_BREAK_START = frozenset("，。、！？：；）》」』】…,.!?:;)]}%~～")
_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


class SafeFormatDict(dict[str, str]):
    """Safe format mapping that substitutes `'-'` for any missing placeholder key."""

    def __missing__(self, key: str) -> str:
        return "-"


def normalize_lang(raw: str | None) -> str | None:
    """Normalize a locale/language tag (`zh_CN`, `ja-JP`, `ko`, `en`) to a supported code."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower().replace("_", "-")
    if not cleaned or cleaned == "auto":
        return None
    prefix = cleaned.split("-", 1)[0]
    if prefix in SUPPORTED_LANGS:
        return prefix
    if cleaned.startswith(("chinese", "chs", "cht")):
        return "zh"
    if cleaned.startswith("japanese"):
        return "ja"
    if cleaned.startswith("korean"):
        return "ko"
    if cleaned.startswith("english"):
        return "en"
    return None


def _detect_os_lang() -> str:
    """Detect user OS language across Windows and Linux/POSIX."""
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        norm = normalize_lang(os.environ.get(env_key))
        if norm is not None:
            return norm

    try:
        loc_code, _enc = locale.getlocale()
        norm = normalize_lang(loc_code)
        if norm is not None:
            return norm
    except Exception:
        pass

    if os.name == "nt":
        try:
            import ctypes

            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            primary = lang_id & 0x3FF
            if primary == 0x04:  # LANG_CHINESE
                return "zh"
            if primary == 0x11:  # LANG_JAPANESE
                return "ja"
            if primary == 0x12:  # LANG_KOREAN
                return "ko"
            if primary == 0x09:  # LANG_ENGLISH
                return "en"
        except Exception:
            pass

    return DEFAULT_LANG


def load_saved_lang(data_dir: Path) -> str | None:
    """Load persisted language preference from `data/settings.json`."""
    settings_path = data_dir / "settings.json"
    if not settings_path.is_file():
        return None
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return normalize_lang(raw.get("lang"))
    except (OSError, json.JSONDecodeError):
        pass
    return None


def save_lang(data_dir: Path, lang: str) -> None:
    """Atomically persist language preference to `data/settings.json`."""
    norm = normalize_lang(lang) or DEFAULT_LANG
    settings_path = data_dir / "settings.json"
    existing: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
    existing["lang"] = norm
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="settings_", suffix=".tmp", dir=str(settings_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(existing, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, settings_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except OSError:
        pass


def resolve_language(
    preferred: str | None = None,
    *,
    data_dir: Path | None = None,
) -> str:
    """Resolve active language: CLI arg > `QUOTAHUD_LANG` > `data/settings.json` > OS > `en`."""
    norm = normalize_lang(preferred)
    if norm is not None:
        return norm
    env_norm = normalize_lang(os.environ.get("QUOTAHUD_LANG"))
    if env_norm is not None:
        return env_norm
    if data_dir is not None:
        saved = load_saved_lang(data_dir)
        if saved is not None:
            return saved
    return _detect_os_lang()


def next_language(current: str) -> str:
    """Cycle to the next supported language (`en -> zh -> ko -> ja -> en`)."""
    norm = normalize_lang(current) or DEFAULT_LANG
    idx = SUPPORTED_LANGS.index(norm)
    return SUPPORTED_LANGS[(idx + 1) % len(SUPPORTED_LANGS)]


def clear_cache() -> None:
    """Clear in-memory locale cache (useful when reloading bundles)."""
    _CACHE.clear()


def load_locale(lang: str = DEFAULT_LANG, *, locales_dir: Path | None = None) -> dict[str, Any]:
    """Load one locale JSON bundle (`locales/{lang}.json`), cached in memory."""
    code = normalize_lang(lang) or DEFAULT_LANG
    base_dir = (locales_dir if locales_dir is not None else _LOCALES_DIR).resolve()
    key = (str(base_dir), code)
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    path = base_dir / f"{code}.json"
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
        except (OSError, json.JSONDecodeError):
            data = {}
    _CACHE[key] = data
    return data


def t(
    key: str,
    lang: str = DEFAULT_LANG,
    *,
    locales_dir: Path | None = None,
    **kwargs: Any,
) -> str:
    """Translate a UI string key with fallback to English and safe placeholder formatting."""
    loc = load_locale(lang, locales_dir=locales_dir)
    ui = loc.get("ui")
    raw: Any = ui.get(key) if isinstance(ui, dict) else None
    if not isinstance(raw, str):
        en_ui = load_locale(DEFAULT_LANG, locales_dir=locales_dir).get("ui")
        raw = en_ui.get(key) if isinstance(en_ui, dict) else None
    if not isinstance(raw, str):
        raw = key
    if not kwargs:
        return raw
    fmt_map = SafeFormatDict({k: str(v) for k, v in kwargs.items()})
    return raw.format_map(fmt_map)


def get_character_archetype(
    agent_key: str,
    lang: str = DEFAULT_LANG,
    *,
    locales_dir: Path | None = None,
) -> str | None:
    """Return localized archetype label for `agent_key` (or English fallback)."""
    for code in (lang, DEFAULT_LANG):
        loc = load_locale(code, locales_dir=locales_dir)
        block = loc.get(agent_key)
        if isinstance(block, dict) and isinstance(block.get("archetype"), str):
            return block["archetype"]
    return None


def get_character_mood_entry(
    agent_key: str,
    mood_id: str,
    lang: str = DEFAULT_LANG,
    *,
    locales_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Return `{"headline": str, "lines": list[str]}` for `(agent_key, mood_id)` with fallbacks."""
    search_order = [
        (lang, agent_key, mood_id),
        (DEFAULT_LANG, agent_key, mood_id),
        (lang, agent_key, "idle"),
        (DEFAULT_LANG, agent_key, "idle"),
    ]
    for code, ag, mid in search_order:
        loc = load_locale(code, locales_dir=locales_dir)
        block = loc.get(ag)
        if not isinstance(block, dict):
            continue
        moods = block.get("moods")
        if not isinstance(moods, dict):
            continue
        entry = moods.get(mid)
        if isinstance(entry, dict) and entry.get("lines"):
            return entry
    return None


# ---------------------------------------------------------------------------
# East Asian display-width (`wcwidth`) helpers (zero external dependencies)
# ---------------------------------------------------------------------------


def char_width(ch: str) -> int:
    """Return terminal cell width (`0`, `1`, or `2`) for a single Unicode character."""
    if not ch:
        return 0
    if ch == "\t":
        return 1
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def strip_ansi(text: str) -> str:
    """Strip ANSI CSI escape sequences from `text`."""
    return _ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    """Compute visible terminal column width of `text`, ignoring ANSI CSI codes."""
    plain = strip_ansi(text)
    return sum(char_width(ch) for ch in plain)


def truncate_display(text: str, max_cols: int, *, ellipsis: str = "…") -> str:
    """Truncate plain `text` so its visible terminal width never exceeds `max_cols`."""
    if max_cols <= 0:
        return ""
    if display_width(text) <= max_cols:
        return text
    ell_w = display_width(ellipsis)
    if max_cols <= ell_w:
        out: list[str] = []
        used = 0
        for ch in text:
            w = char_width(ch)
            if used + w > max_cols:
                break
            out.append(ch)
            used += w
        return "".join(out)

    budget = max_cols - ell_w
    out = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out) + ellipsis


def pad_right(text: str, width: int) -> str:
    """Left-align `text` (ANSI-safe) by padding trailing spaces to reach `width` display columns."""
    w = display_width(text)
    if w >= width:
        return text
    return text + (" " * (width - w))


def pad_left(text: str, width: int) -> str:
    """Right-align `text` (ANSI-safe) by padding leading spaces to reach `width` display columns."""
    w = display_width(text)
    if w >= width:
        return text
    return (" " * (width - w)) + text


def pad_center(text: str, width: int) -> str:
    """Center `text` (ANSI-safe) within `width` display columns."""
    w = display_width(text)
    if w >= width:
        return text
    total = width - w
    left = total // 2
    right = total - left
    return (" " * left) + text + (" " * right)


def _is_cjk_char(ch: str) -> bool:
    """Return True if `ch` is a wide CJK/Hangul/Kana character that can wrap per character."""
    return unicodedata.east_asian_width(ch) in ("W", "F")


def wrap_display(text: str, width: int) -> list[str]:
    """Wrap `text` to `<= width` terminal columns, supporting English words and CJK/KO/JA characters."""
    if width <= 0:
        return [""]
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return [""]

    # Tokenize into space-separated chunks, splitting wide CJK characters individually while
    # keeping ASCII/Latin words intact so English never breaks mid-word.
    tokens: list[str] = []
    buf: list[str] = []
    for ch in cleaned:
        if ch == " ":
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(" ")
        elif _is_cjk_char(ch):
            if buf:
                tokens.append("".join(buf))
                buf = []
            tokens.append(ch)
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))

    lines: list[str] = []
    cur = ""
    cur_w = 0

    for tok in tokens:
        if tok == " ":
            if not cur:
                continue
            if cur_w + 1 <= width:
                cur += " "
                cur_w += 1
            else:
                lines.append(cur.rstrip())
                cur = ""
                cur_w = 0
            continue

        tw = display_width(tok)
        if cur_w + tw <= width:
            cur += tok
            cur_w += tw
            continue

        # Avoid pushing closing punctuation onto a new line if cur is empty; otherwise wrap.
        if cur:
            lines.append(cur.rstrip())
            cur = ""
            cur_w = 0

        if tw <= width:
            cur = tok
            cur_w = tw
        else:
            # Oversized single ASCII token: hard-split by display column width.
            for ch in tok:
                cw = char_width(ch)
                if cur_w + cw > width and cur:
                    lines.append(cur)
                    cur = ch
                    cur_w = cw
                else:
                    cur += ch
                    cur_w += cw

    if cur.strip():
        lines.append(cur.rstrip())
    return lines or [""]
