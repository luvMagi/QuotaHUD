"""Zero-dependency pure-stdlib PNG sprite decoder and TrueColor half-block stage renderer.

Designed as the runtime sprite stage for `quotahud.py` (no Pillow or third-party
packages required on Windows or Arch Linux).

Supported asset formats under `sprites/<agent>/`:
1. Frame sequence PNGs (`idle_01.png`, `idle_02.png`, ...) with optional `sprite.json`
2. Horizontal sprite sheet PNG (`sheet.png` + `sprite.json` with `frame_width`/`frame_height`)

Supports standard 8-bit non-interlaced PNG files:
- RGBA (color type 6)
- RGB  (color type 2)
- Indexed palette PLTE + optional tRNS (color type 3)
- Grayscale / Grayscale+Alpha (color types 0 and 4)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import struct
from typing import Any
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

ANSI_RESET = "\x1b[0m"
ANSI_BOLD = "\x1b[1m"
ANSI_DIM = "\x1b[2m"
ANSI_CYAN = "\x1b[36m"
ANSI_BRIGHT_CYAN = "\x1b[96m"
ANSI_GREEN = "\x1b[32m"
ANSI_BRIGHT_GREEN = "\x1b[92m"
ANSI_YELLOW = "\x1b[33m"
ANSI_BRIGHT_YELLOW = "\x1b[93m"
ANSI_BRIGHT_RED = "\x1b[91m"
ANSI_MAGENTA = "\x1b[95m"
ANSI_WHITE = "\x1b[97m"

AGENT_ORDER = ("gemini", "codex", "claude")

AGENT_META: dict[str, dict[str, str]] = {
    "gemini": {
        "label": "Gemini",
        "archetype": "Heterochromia Catgirl",
        "accent": ANSI_MAGENTA,
    },
    "codex": {
        "label": "Codex",
        "archetype": "Dragon-Horn Girl",
        "accent": ANSI_BRIGHT_CYAN,
    },
    "claude": {
        "label": "Claude",
        "archetype": "Long-Hair Orange Girl",
        "accent": ANSI_BRIGHT_YELLOW,
    },
}

STAGE_COLS = 48  # left portrait canvas width in terminal columns
STAGE_ROWS = 32  # left portrait canvas height in terminal rows (fits 86x50 window, native 64px tall)
MOSAIC_MAX_W = STAGE_COLS // 2  # <= 24px wide renders as crisp full-block `██` (2 cols x 1 row per pixel)
MOSAIC_MAX_H = STAGE_ROWS       # <= 32px tall renders as crisp full-block `██`
STAGE_SPRITE_W = STAGE_COLS
STAGE_SPRITE_H = STAGE_ROWS * 2  # native 48x64 px (3:4 portrait) in half-block `▀` mode


@dataclass
class LoadedSprite:
    """Pre-rendered ANSI frames for one character across optional mood states."""

    key: str
    name: str
    archetype: str
    fps: float = 4.0
    width: int = 0
    height: int = 0
    states: dict[str, list[list[str]]] = field(default_factory=dict)
    error: str | None = None

    @property
    def has_frames(self) -> bool:
        return any(bool(frames) for frames in self.states.values())

    def frames_for(self, mood: str) -> list[list[str]]:
        """Select frames for the requested mood, falling back to `idle` or first state."""
        for candidate in (mood, "idle", "default"):
            frames = self.states.get(candidate)
            if frames:
                return frames
        for frames in self.states.values():
            if frames:
                return frames
        return []


def _paeth_predictor(a: int, b: int, c: int) -> int:
    """Standard PNG Paeth filter predictor."""
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgba(path: Path) -> tuple[int, int, list[list[tuple[int, int, int, int]]]]:
    """Decode a standard 8-bit non-interlaced PNG into an RGBA 2D pixel grid."""
    raw = path.read_bytes()
    if len(raw) < 8 or raw[:8] != PNG_SIGNATURE:
        raise ValueError(f"{path.name}: not a valid PNG file")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    palette: list[tuple[int, int, int]] = []
    trns: bytes = b""
    idat_parts: list[bytes] = []

    while pos + 8 <= len(raw):
        length, chunk_type = struct.unpack(">I4s", raw[pos : pos + 8])
        pos += 8
        chunk_data = raw[pos : pos + length]
        pos += length + 4  # skip CRC32

        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
        elif chunk_type == b"PLTE":
            palette = [
                (chunk_data[i], chunk_data[i + 1], chunk_data[i + 2])
                for i in range(0, len(chunk_data) - 2, 3)
            ]
        elif chunk_type == b"tRNS":
            trns = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if bit_depth != 8:
        raise ValueError(f"{path.name}: only 8-bit PNG supported (got {bit_depth}-bit)")
    if interlace != 0:
        raise ValueError(f"{path.name}: interlaced PNG is not supported")
    if color_type not in (0, 2, 3, 4, 6):
        raise ValueError(f"{path.name}: unsupported PNG color type {color_type}")

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map[color_type]
    stride = width * bpp
    decompressed = zlib.decompress(b"".join(idat_parts))

    expected = height * (stride + 1)
    if len(decompressed) < expected:
        raise ValueError(f"{path.name}: truncated IDAT stream")

    prev_row = bytearray(stride)
    pixels: list[list[tuple[int, int, int, int]]] = []
    offset = 0

    for _y in range(height):
        filt = decompressed[offset]
        offset += 1
        scan = bytearray(decompressed[offset : offset + stride])
        offset += stride

        if filt == 0:
            pass
        elif filt == 1:  # Sub
            for i in range(bpp, stride):
                scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
        elif filt == 2:  # Up
            for i in range(stride):
                scan[i] = (scan[i] + prev_row[i]) & 0xFF
        elif filt == 3:  # Average
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:  # Paeth
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"{path.name}: unknown PNG filter {filt}")

        row_rgba: list[tuple[int, int, int, int]] = []
        if color_type == 6:
            for i in range(0, stride, 4):
                row_rgba.append((scan[i], scan[i + 1], scan[i + 2], scan[i + 3]))
        elif color_type == 2:
            for i in range(0, stride, 3):
                row_rgba.append((scan[i], scan[i + 1], scan[i + 2], 255))
        elif color_type == 3:
            for idx in scan:
                r, g, b = palette[idx] if idx < len(palette) else (0, 0, 0)
                a = trns[idx] if idx < len(trns) else 255
                row_rgba.append((r, g, b, a))
        elif color_type == 4:
            for i in range(0, stride, 2):
                v = scan[i]
                row_rgba.append((v, v, v, scan[i + 1]))
        else:  # color_type == 0
            for v in scan:
                row_rgba.append((v, v, v, 255))

        pixels.append(row_rgba)
        prev_row = scan

    return width, height, pixels


def _resize_nearest(
    pixels: list[list[tuple[int, int, int, int]]],
    target_w: int,
    target_h: int,
) -> list[list[tuple[int, int, int, int]]]:
    """Nearest-neighbor resize to preserve sharp pixel-art edges."""
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == target_w and src_h == target_h:
        return pixels
    out: list[list[tuple[int, int, int, int]]] = []
    for y in range(target_h):
        sy = min(src_h - 1, int(y * src_h / target_h))
        src_row = pixels[sy]
        out.append([src_row[min(src_w - 1, int(x * src_w / target_w))] for x in range(target_w)])
    return out


def _render_rgba_mosaic_blocks(
    pixels: list[list[tuple[int, int, int, int]]],
    *,
    canvas_cols: int = STAGE_COLS,
) -> list[str]:
    """Render chunky pixel art using full-block `██` (1px = 2 cols x 1 row, razor-sharp mosaic)."""
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == 0 or src_h == 0:
        return []

    rendered_w = src_w * 2
    pad_left = max(0, (canvas_cols - rendered_w) // 2)
    pad_right = max(0, canvas_cols - rendered_w - pad_left)
    left_str = " " * pad_left
    right_str = " " * pad_right

    lines: list[str] = []
    for row in pixels:
        parts: list[str] = [left_str] if pad_left else []
        last_style = ""
        for r, g, b, a in row:
            if a < 128:
                if last_style:
                    parts.append(ANSI_RESET)
                    last_style = ""
                parts.append("  ")
            else:
                style = f"\x1b[38;2;{r};{g};{b}m"
                if style != last_style:
                    parts.append(style)
                    last_style = style
                parts.append("██")
        if last_style:
            parts.append(ANSI_RESET)
        if pad_right:
            parts.append(right_str)
        lines.append("".join(parts))
    return lines


def render_rgba_to_halfblocks(
    pixels: list[list[tuple[int, int, int, int]]],
    *,
    max_w: int = STAGE_SPRITE_W,
    max_h: int = STAGE_SPRITE_H,
) -> list[str]:
    """Convert an RGBA pixel grid into crisp TrueColor ANSI lines.

    Sprites <= 24x32 px automatically use full-block `██` mosaic mode (1px = 2 cols x 1 row)
    for sharp retro square blocks. Larger sprites use half-block `▀` mode up to native 48x64 px.
    """
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == 0 or src_h == 0:
        return []

    if src_w <= MOSAIC_MAX_W and src_h <= MOSAIC_MAX_H:
        return _render_rgba_mosaic_blocks(pixels, canvas_cols=STAGE_COLS)

    if src_w > max_w or src_h > max_h:
        scale = min(max_w / src_w, max_h / src_h)
        new_w = max(2, int(round(src_w * scale)))
        new_h = max(2, int(round(src_h * scale)))
        if new_h % 2 == 1:
            new_h = max(2, new_h - 1)
        pixels = _resize_nearest(pixels, new_w, new_h)
        src_h = new_h
        src_w = new_w

    # Pad odd height by 1 transparent row so half-block pairing is exact.
    if src_h % 2 == 1:
        pixels = [*pixels, [(0, 0, 0, 0)] * src_w]
        src_h += 1

    pad_left = max(0, (STAGE_COLS - src_w) // 2)
    pad_right = max(0, STAGE_COLS - src_w - pad_left)
    left_str = " " * pad_left
    right_str = " " * pad_right

    lines: list[str] = []
    for y in range(0, src_h, 2):
        top_row = pixels[y]
        bot_row = pixels[y + 1]
        parts: list[str] = [left_str] if pad_left else []
        last_style = ""
        for x in range(src_w):
            r1, g1, b1, a1 = top_row[x]
            r2, g2, b2, a2 = bot_row[x]
            t_vis = a1 >= 128
            b_vis = a2 >= 128

            if not t_vis and not b_vis:
                if last_style:
                    parts.append(ANSI_RESET)
                    last_style = ""
                parts.append(" ")
            elif t_vis and b_vis:
                style = f"\x1b[38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m"
                if style != last_style:
                    parts.append(style)
                    last_style = style
                parts.append("▀")
            elif t_vis:
                style = f"\x1b[0;38;2;{r1};{g1};{b1}m"
                if style != last_style:
                    parts.append(style)
                    last_style = style
                parts.append("▀")
            else:
                style = f"\x1b[0;38;2;{r2};{g2};{b2}m"
                if style != last_style:
                    parts.append(style)
                    last_style = style
                parts.append("▄")

        if last_style:
            parts.append(ANSI_RESET)
        if pad_right:
            parts.append(right_str)
        lines.append("".join(parts))

    return lines


def _slice_horizontal_sheet(
    pixels: list[list[tuple[int, int, int, int]]],
    frame_w: int,
    frame_h: int,
) -> list[list[list[tuple[int, int, int, int]]]]:
    """Slice a horizontal sprite sheet RGBA grid into individual frames."""
    total_h = len(pixels)
    total_w = len(pixels[0]) if total_h else 0
    if frame_w <= 0 or frame_h <= 0 or total_w < frame_w or total_h < frame_h:
        return []
    count = total_w // frame_w
    frames: list[list[list[tuple[int, int, int, int]]]] = []
    for idx in range(count):
        x0 = idx * frame_w
        frames.append([row[x0 : x0 + frame_w] for row in pixels[:frame_h]])
    return frames


def load_agent_sprite(agent_key: str, sprites_dir: Path) -> LoadedSprite:
    """Load and pre-render all sprite frames for one agent (`gemini`, `codex`, `claude`)."""
    meta = AGENT_META.get(agent_key, {"label": agent_key.title(), "archetype": "Agent"})
    sprite = LoadedSprite(
        key=agent_key,
        name=meta["label"],
        archetype=meta["archetype"],
    )
    agent_dir = sprites_dir / agent_key
    if not agent_dir.is_dir():
        return sprite

    manifest_path = agent_dir / "sprite.json"
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        try:
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                manifest = parsed
        except (OSError, json.JSONDecodeError) as exc:
            sprite.error = f"invalid sprite.json: {exc}"
            return sprite

    if isinstance(manifest.get("name"), str) and manifest["name"].strip():
        sprite.name = manifest["name"].strip()
    if isinstance(manifest.get("archetype"), str) and manifest["archetype"].strip():
        sprite.archetype = manifest["archetype"].strip()
    if isinstance(manifest.get("fps"), (int, float)) and manifest["fps"] > 0:
        sprite.fps = max(0.5, min(20.0, float(manifest["fps"])))

    # Mode 1: Horizontal sprite sheet defined in sprite.json
    if isinstance(manifest.get("sheet"), str):
        sheet_path = agent_dir / manifest["sheet"]
        if sheet_path.is_file():
            try:
                w, h, px = decode_png_rgba(sheet_path)
                fw = int(manifest.get("frame_width") or h)
                fh = int(manifest.get("frame_height") or h)
                raw_frames = _slice_horizontal_sheet(px, fw, fh)
                rendered = [render_rgba_to_halfblocks(frame) for frame in raw_frames]
                if rendered:
                    sprite.width, sprite.height = fw, fh
                    sprite.states["idle"] = rendered
                    return sprite
            except Exception as exc:
                sprite.error = str(exc)
                return sprite

    # Mode 2: Explicit state -> PNG file list in sprite.json
    states_cfg = manifest.get("states")
    if isinstance(states_cfg, dict) and states_cfg:
        for state_name, files in states_cfg.items():
            if not isinstance(files, list):
                continue
            rendered_frames: list[list[str]] = []
            for fname in files:
                fpath = agent_dir / str(fname)
                if not fpath.is_file():
                    continue
                try:
                    w, h, px = decode_png_rgba(fpath)
                    if sprite.width == 0:
                        sprite.width, sprite.height = w, h
                    rendered_frames.append(render_rgba_to_halfblocks(px))
                except Exception as exc:
                    sprite.error = str(exc)
            if rendered_frames:
                sprite.states[str(state_name)] = rendered_frames
        if sprite.has_frames:
            return sprite

    # Mode 3: Auto-discover sorted *.png files in sprites/<agent>/
    pngs = sorted(agent_dir.glob("*.png"))
    rendered_auto: list[list[str]] = []
    for fpath in pngs:
        try:
            w, h, px = decode_png_rgba(fpath)
            if sprite.width == 0:
                sprite.width, sprite.height = w, h
            rendered_auto.append(render_rgba_to_halfblocks(px))
        except Exception as exc:
            sprite.error = str(exc)
    if rendered_auto:
        sprite.states["idle"] = rendered_auto

    return sprite


def load_all_sprites(sprites_dir: Path) -> dict[str, LoadedSprite]:
    """Load sprites for all configured agents (`gemini`, `codex`, `claude`)."""
    return {key: load_agent_sprite(key, sprites_dir) for key in AGENT_ORDER}


def _placeholder_portrait(agent_key: str) -> list[str]:
    """Build a clean 48x32 placeholder card when an agent has no PNG sprites yet."""
    meta = AGENT_META.get(agent_key, {"label": agent_key.title(), "archetype": "Agent", "accent": ANSI_CYAN})
    accent = meta["accent"]
    w = STAGE_COLS
    inner = w - 2
    lines: list[str] = [f"{ANSI_DIM}┌{'─' * inner}┐{ANSI_RESET}"]
    center_rows = {
        12: f"{ANSI_BOLD}{accent}{meta['label'].upper():^{inner}}{ANSI_RESET}",
        14: f"{ANSI_DIM}{meta['archetype']:^{inner}}{ANSI_RESET}",
        17: f"{ANSI_DIM}{'drop 48x64 transparent PNG(s) into:':^{inner}}{ANSI_RESET}",
        18: f"{ANSI_WHITE}{f'sprites/{agent_key}/':^{inner}}{ANSI_RESET}",
    }
    for row in range(1, STAGE_ROWS - 1):
        content = center_rows.get(row, " " * inner)
        lines.append(f"{ANSI_DIM}│{ANSI_RESET}{content}{ANSI_DIM}│{ANSI_RESET}")
    lines.append(f"{ANSI_DIM}└{'─' * inner}┘{ANSI_RESET}")
    return lines


def _wrap_text(text: str, width: int) -> list[str]:
    """Simple word-wrap for ASCII/English speech bubble text."""
    words = text.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= width:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def render_stage_lines(
    *,
    active_key: str,
    sprites: dict[str, LoadedSprite],
    frame_index: int,
    mood: str,
    headline: str,
    speech: str,
    detail: str,
) -> list[str]:
    """Compose the 21-row animation stage: 42x21 sprite on the left + live card on the right."""
    sprite = sprites.get(active_key) or LoadedSprite(key=active_key, name=active_key.title(), archetype="")
    frames = sprite.frames_for(mood)
    if frames:
        portrait = frames[frame_index % len(frames)]
        # Pad/trim vertically to exact STAGE_ROWS
        if len(portrait) < STAGE_ROWS:
            pad_top = (STAGE_ROWS - len(portrait)) // 2
            pad_bot = STAGE_ROWS - len(portrait) - pad_top
            blank = " " * STAGE_COLS
            portrait = ([blank] * pad_top) + portrait + ([blank] * pad_bot)
        else:
            portrait = portrait[:STAGE_ROWS]
    else:
        portrait = _placeholder_portrait(active_key)

    meta = AGENT_META.get(active_key, {"label": active_key.title(), "archetype": "", "accent": ANSI_CYAN})
    accent = meta["accent"]

    # Right column (33 chars wide): character tabs, profile, speech bubble, asset info
    tabs: list[str] = []
    for idx, key in enumerate(AGENT_ORDER, start=1):
        lbl = AGENT_META[key]["label"]
        loaded = sprites[key].has_frames if key in sprites else False
        dot = "*" if loaded else ""
        if key == active_key:
            tabs.append(f"{ANSI_BOLD}{AGENT_META[key]['accent']}[{idx}]{lbl}{dot}{ANSI_RESET}")
        else:
            tabs.append(f"{ANSI_DIM}[{idx}]{lbl}{dot}{ANSI_RESET}")

    bubble_w = 29
    wrapped = _wrap_text(speech, bubble_w)[:5]

    right: list[str] = [
        " ".join(tabs),
        f"{ANSI_DIM}{'─' * 33}{ANSI_RESET}",
        f"{ANSI_BOLD}{accent}{sprite.name}{ANSI_RESET}",
        f"{ANSI_DIM}{sprite.archetype[:33]}{ANSI_RESET}",
        "",
        f"{ANSI_BOLD}{ANSI_WHITE}{headline[:33]}{ANSI_RESET}",
        f"{ANSI_DIM}{detail[:33]}{ANSI_RESET}",
        "",
        f"{ANSI_DIM}╭{'─' * (bubble_w + 2)}╮{ANSI_RESET}",
    ]
    for line in wrapped:
        right.append(f"{ANSI_DIM}│{ANSI_RESET} {ANSI_WHITE}{line:<{bubble_w}}{ANSI_RESET} {ANSI_DIM}│{ANSI_RESET}")
    right.append(f"{ANSI_DIM}╰{'─' * (bubble_w + 2)}╯{ANSI_RESET}")

    # Pad down to bottom metadata lines
    while len(right) < STAGE_ROWS - 3:
        right.append("")

    if sprite.has_frames:
        f_count = len(frames)
        mode_tag = "mosaic ██" if (sprite.width <= MOSAIC_MAX_W and sprite.height <= MOSAIC_MAX_H) else "half ▀"
        right.append(
            f"{ANSI_DIM}{sprite.width}x{sprite.height} {mode_tag} · {f_count}f@{sprite.fps:.1f}fps{ANSI_RESET}"
        )
    elif sprite.error:
        right.append(f"{ANSI_BRIGHT_RED}err: {sprite.error[:27]}{ANSI_RESET}")
    else:
        right.append(f"{ANSI_DIM}sprite: awaiting PNG{ANSI_RESET}")

    right.append(f"{ANSI_DIM}keys: [1-3] girl · [Tab] next{ANSI_RESET}")
    right.append(f"{ANSI_DIM}spec: sprites/SPEC.md{ANSI_RESET}")

    composed: list[str] = []
    for row in range(STAGE_ROWS):
        r_text = right[row] if row < len(right) else ""
        composed.append(f" {portrait[row]}  {r_text}")
    return composed
