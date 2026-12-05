"""Zero-dependency pure-stdlib PNG sprite decoder and multi-protocol terminal renderer.

Designed as the runtime sprite stage for `quotahud.py` (no Pillow or third-party
packages required on Windows or Arch Linux).

Supported rendering backends (auto-detected, toggleable live with `[G]`):
- `sixel`:     Real monitor pixels via Sixel (`\x1bP0;1q...\x1b\\`), native on
               Windows Terminal, foot, WezTerm, mlterm
- `kitty`:     Lossless 32-bit RGBA via Kitty Graphics Protocol (`\x1b_G...\x1b\\`),
               native on kitty, Ghostty, WezTerm
- `halfblock`: Universal TrueColor Unicode fallback (`▀` / `██`), works everywhere

Supported asset formats under `sprites/<agent>/`:
1. Frame sequence PNGs (`idle_01.png`, `idle_02.png`, ...) with optional `sprite.json`
2. Horizontal sprite sheet PNG (`sheet.png` + `sprite.json` with `frame_width`/`frame_height`)
"""
from __future__ import annotations

import base64
from collections import Counter
from dataclasses import dataclass, field
import json
import os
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
STAGE_ROWS = 32  # left portrait canvas height in terminal rows
MOSAIC_MAX_W = STAGE_COLS // 2
MOSAIC_MAX_H = STAGE_ROWS
STAGE_SPRITE_W = STAGE_COLS
STAGE_SPRITE_H = STAGE_ROWS * 2

# Default target physical pixel footprint for Sixel/Kitty (fits cleanly above the bottom filename row).
DEFAULT_GRAPHIC_BOX_W = 384
DEFAULT_GRAPHIC_BOX_H = 512
DEFAULT_SLIDESHOW_FPS = 0.5  # 2.0 seconds per image
MIN_PIXEL_SCALE = 1
MAX_PIXEL_SCALE = 8

RgbaGrid = list[list[tuple[int, int, int, int]]]


def detect_graphics_mode(preferred: str = "auto") -> str:
    """Resolve the best supported terminal graphics backend (`sixel`, `kitty`, or `halfblock`)."""
    choice = (preferred or os.environ.get("QUOTAHUD_GRAPHICS") or "auto").strip().lower()
    if choice in ("sixel", "kitty", "halfblock"):
        return choice

    term = os.environ.get("TERM", "").lower()
    term_prog = os.environ.get("TERM_PROGRAM", "").lower()
    if os.environ.get("KITTY_WINDOW_ID") or term in ("xterm-kitty", "xterm-ghostty") or term_prog in ("ghostty", "wezterm"):
        return "kitty"
    if os.environ.get("WT_SESSION") or term.startswith("foot") or term_prog == "mlterm":
        return "sixel"
    return "halfblock"


def default_pixel_scale(width: int, height: int) -> int:
    """Compute a crisp integer pixel scale fitting comfortably inside the stage box."""
    if width <= 0 or height <= 0:
        return 4
    scale = min(DEFAULT_GRAPHIC_BOX_W // width, DEFAULT_GRAPHIC_BOX_H // height)
    return max(MIN_PIXEL_SCALE, min(MAX_PIXEL_SCALE, scale))


@dataclass
class LoadedSprite:
    """Decoded RGBA frames plus lazy-cached ANSI/Sixel/Kitty payloads per state."""

    key: str
    name: str
    archetype: str
    fps: float = DEFAULT_SLIDESHOW_FPS
    width: int = 0
    height: int = 0
    states: dict[str, list[list[str]]] = field(default_factory=dict)
    raw_states: dict[str, list[RgbaGrid]] = field(default_factory=dict)
    name_states: dict[str, list[str]] = field(default_factory=dict)
    _graphic_cache: dict[tuple[str, str, int, int], str] = field(default_factory=dict, repr=False)
    error: str | None = None

    @property
    def has_frames(self) -> bool:
        return any(bool(frames) for frames in self.states.values())

    def resolve_state(self, mood: str) -> str | None:
        """Pick the best available state key for the requested mood."""
        for candidate in (mood, "idle", "default"):
            if self.states.get(candidate):
                return candidate
        for key, frames in self.states.items():
            if frames:
                return key
        return None

    def frames_for(self, mood: str) -> list[list[str]]:
        """Return pre-rendered half-block ANSI frames for the requested mood."""
        state = self.resolve_state(mood)
        return self.states.get(state, []) if state else []

    def raw_frames_for(self, mood: str) -> list[RgbaGrid]:
        """Return decoded RGBA pixel grids for the requested mood."""
        state = self.resolve_state(mood)
        return self.raw_states.get(state, []) if state else []

    def frame_info(self, mood: str, frame_index: int) -> tuple[str, int, int, int, int]:
        """Return `(filename, width, height, 1_based_pos, total_frames)` for the active frame."""
        state = self.resolve_state(mood)
        if not state:
            return ("", 0, 0, 0, 0)
        raw_frames = self.raw_states.get(state) or []
        names = self.name_states.get(state) or []
        if not raw_frames:
            return ("", 0, 0, 0, 0)
        idx = frame_index % len(raw_frames)
        grid = raw_frames[idx]
        h = len(grid)
        w = len(grid[0]) if h else 0
        fname = names[idx] if idx < len(names) else f"frame_{idx + 1}.png"
        return (fname, w, h, idx + 1, len(raw_frames))

    def graphic_payload(self, mode: str, mood: str, frame_index: int, scale: int) -> str | None:
        """Return a cached Sixel or Kitty escape payload for the requested frame and scale."""
        state = self.resolve_state(mood)
        if not state:
            return None
        raw_frames = self.raw_states.get(state)
        if not raw_frames:
            return None
        idx = frame_index % len(raw_frames)
        cache_key = (mode, state, idx, scale)
        cached = self._graphic_cache.get(cache_key)
        if cached is not None:
            return cached
        grid = raw_frames[idx]
        if mode == "sixel":
            payload = encode_rgba_to_sixel(grid, scale=scale)
        elif mode == "kitty":
            payload = encode_rgba_to_kitty(grid, scale=scale)
        else:
            return None
        self._graphic_cache[cache_key] = payload
        return payload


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


def decode_png_rgba(path: Path) -> tuple[int, int, RgbaGrid]:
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
    pixels: RgbaGrid = []
    offset = 0

    for _y in range(height):
        filt = decompressed[offset]
        offset += 1
        scan = bytearray(decompressed[offset : offset + stride])
        offset += stride

        if filt == 0:
            pass
        elif filt == 1:
            for i in range(bpp, stride):
                scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                scan[i] = (scan[i] + prev_row[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:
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
        else:
            for v in scan:
                row_rgba.append((v, v, v, 255))

        pixels.append(row_rgba)
        prev_row = scan

    return width, height, pixels


def _quantize_for_sixel(pixels: RgbaGrid, max_colors: int = 250) -> tuple[list[tuple[int, int, int]], list[list[int]]]:
    """Quantize opaque RGBA pixels into at most `max_colors` RGB palette entries.

    Returns `(palette, index_grid)` where `-1` denotes transparent (`alpha < 128`).
    Exact and lossless whenever unique opaque colors <= `max_colors`.
    """
    unique: dict[tuple[int, int, int], int] = {}
    for row in pixels:
        for r, g, b, a in row:
            if a >= 128:
                rgb = (r, g, b)
                if rgb not in unique:
                    unique[rgb] = len(unique)

    if len(unique) <= max_colors:
        palette = [rgb for rgb, _ in sorted(unique.items(), key=lambda kv: kv[1])]
        grid = [
            [unique[(r, g, b)] if a >= 128 else -1 for r, g, b, a in row]
            for row in pixels
        ]
        return palette, grid

    # 5-bit RGB bucketing (32x32x32) keeping top frequent buckets by mean color.
    bucket_counts: Counter[tuple[int, int, int]] = Counter()
    bucket_sums: dict[tuple[int, int, int], list[int]] = {}
    for row in pixels:
        for r, g, b, a in row:
            if a < 128:
                continue
            bk = (r >> 3, g >> 3, b >> 3)
            bucket_counts[bk] += 1
            acc = bucket_sums.get(bk)
            if acc is None:
                bucket_sums[bk] = [r, g, b]
            else:
                acc[0] += r
                acc[1] += g
                acc[2] += b

    top_buckets = [bk for bk, _ in bucket_counts.most_common(max_colors)]
    palette: list[tuple[int, int, int]] = []
    bk_to_idx: dict[tuple[int, int, int], int] = {}
    for idx, bk in enumerate(top_buckets):
        cnt = bucket_counts[bk]
        sr, sg, sb = bucket_sums[bk]
        palette.append((sr // cnt, sg // cnt, sb // cnt))
        bk_to_idx[bk] = idx

    def _map_bk(bk: tuple[int, int, int]) -> int:
        hit = bk_to_idx.get(bk)
        if hit is not None:
            return hit
        r, g, b = (bk[0] << 3) + 4, (bk[1] << 3) + 4, (bk[2] << 3) + 4
        best = min(
            range(len(palette)),
            key=lambda i: (r - palette[i][0]) ** 2 + (g - palette[i][1]) ** 2 + (b - palette[i][2]) ** 2,
        )
        bk_to_idx[bk] = best
        return best

    grid = [
        [_map_bk((r >> 3, g >> 3, b >> 3)) if a >= 128 else -1 for r, g, b, a in row]
        for row in pixels
    ]
    return palette, grid


def _sixel_rle(chars: list[str], scale: int) -> str:
    """Run-length encode a Sixel scanline where each logical column spans `scale` pixels."""
    if not chars:
        return ""
    out: list[str] = []
    prev = chars[0]
    run = scale
    for ch in chars[1:]:
        if ch == prev:
            run += scale
        else:
            if run >= 4:
                out.append(f"!{run}{prev}")
            else:
                out.append(prev * run)
            prev = ch
            run = scale
    if run >= 4:
        out.append(f"!{run}{prev}")
    else:
        out.append(prev * run)
    return "".join(out)


def encode_rgba_to_sixel(pixels: RgbaGrid, *, scale: int = 4) -> str:
    """Encode an RGBA pixel grid to a transparent-background Sixel escape sequence.

    Uses crisp nearest-neighbor integer scaling (`scale`) and RLE compression.
    """
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == 0 or src_h == 0:
        return ""

    scale = max(MIN_PIXEL_SCALE, min(MAX_PIXEL_SCALE, int(scale)))
    out_w = src_w * scale
    out_h = src_h * scale

    palette, idx_grid = _quantize_for_sixel(pixels)
    if not palette:
        return ""

    # P2=1 -> keep untouched background pixels transparent.
    parts: list[str] = [f'\x1bP0;1q"1;1;{out_w};{out_h}']
    for c_idx, (r, g, b) in enumerate(palette):
        parts.append(f"#{c_idx};2;{round(r * 100 / 255)};{round(g * 100 / 255)};{round(b * 100 / 255)}")

    # Emit 6-physical-pixel-tall Sixel bands.
    for band_y in range(0, out_h, 6):
        band_rows: list[list[int]] = []
        active_colors: set[int] = set()
        for bit in range(6):
            py = band_y + bit
            if py >= out_h:
                break
            src_row = idx_grid[py // scale]
            band_rows.append(src_row)
            for cid in src_row:
                if cid >= 0:
                    active_colors.add(cid)

        if not active_colors:
            parts.append("-")
            continue

        ordered_colors = sorted(active_colors)
        for ci_pos, cid in enumerate(ordered_colors):
            masks: list[int] = [0] * src_w
            last_nonzero = -1
            for bit, src_row in enumerate(band_rows):
                bit_val = 1 << bit
                for x, val in enumerate(src_row):
                    if val == cid:
                        masks[x] |= bit_val
                        if x > last_nonzero:
                            last_nonzero = x
            if last_nonzero < 0:
                continue
            chars = [chr(63 + m) for m in masks[: last_nonzero + 1]]
            sep = "-" if ci_pos == len(ordered_colors) - 1 else "$"
            parts.append(f"#{cid}{_sixel_rle(chars, scale)}{sep}")

    parts.append("\x1b\\")
    return "".join(parts)


def encode_rgba_to_kitty(pixels: RgbaGrid, *, scale: int = 4) -> str:
    """Encode an RGBA pixel grid to a lossless zlib-compressed Kitty Graphics payload."""
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == 0 or src_h == 0:
        return ""

    scale = max(MIN_PIXEL_SCALE, min(MAX_PIXEL_SCALE, int(scale)))
    out_w = src_w * scale
    out_h = src_h * scale

    raw = bytearray()
    for row in pixels:
        scaled_row = bytearray()
        for r, g, b, a in row:
            px_bytes = bytes((r, g, b, a))
            scaled_row.extend(px_bytes * scale)
        for _ in range(scale):
            raw.extend(scaled_row)

    b64 = base64.b64encode(zlib.compress(bytes(raw), level=6)).decode("ascii")
    chunk_size = 4096
    chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)]
    out: list[str] = []
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            out.append(f"\x1b_Ga=T,f=32,s={out_w},v={out_h},o=z,q=2,C=1,m={more};{chunk}\x1b\\")
        else:
            out.append(f"\x1b_Gm={more};{chunk}\x1b\\")
    return "".join(out)


def _resize_nearest(pixels: RgbaGrid, target_w: int, target_h: int) -> RgbaGrid:
    """Nearest-neighbor resize to preserve sharp pixel-art edges."""
    src_h = len(pixels)
    src_w = len(pixels[0]) if src_h else 0
    if src_w == target_w and src_h == target_h:
        return pixels
    out: RgbaGrid = []
    for y in range(target_h):
        sy = min(src_h - 1, int(y * src_h / target_h))
        src_row = pixels[sy]
        out.append([src_row[min(src_w - 1, int(x * src_w / target_w))] for x in range(target_w)])
    return out


def _render_rgba_mosaic_blocks(pixels: RgbaGrid, *, canvas_cols: int = STAGE_COLS) -> list[str]:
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
    pixels: RgbaGrid,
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


def _slice_horizontal_sheet(pixels: RgbaGrid, frame_w: int, frame_h: int) -> list[RgbaGrid]:
    """Slice a horizontal sprite sheet RGBA grid into individual frames."""
    total_h = len(pixels)
    total_w = len(pixels[0]) if total_h else 0
    if frame_w <= 0 or frame_h <= 0 or total_w < frame_w or total_h < frame_h:
        return []
    count = total_w // frame_w
    frames: list[RgbaGrid] = []
    for idx in range(count):
        x0 = idx * frame_w
        frames.append([row[x0 : x0 + frame_w] for row in pixels[:frame_h]])
    return frames


def load_agent_sprite(agent_key: str, sprites_dir: Path) -> LoadedSprite:
    """Load all sprite frames for one agent (`gemini`, `codex`, `claude`)."""
    meta = AGENT_META.get(agent_key, {"label": agent_key.title(), "archetype": "Agent"})
    sprite = LoadedSprite(key=agent_key, name=meta["label"], archetype=meta["archetype"])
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

    # Mode 1: Horizontal sprite sheet
    if isinstance(manifest.get("sheet"), str):
        sheet_name = manifest["sheet"]
        sheet_path = agent_dir / sheet_name
        if sheet_path.is_file():
            try:
                _w, h, px = decode_png_rgba(sheet_path)
                fw = int(manifest.get("frame_width") or h)
                fh = int(manifest.get("frame_height") or h)
                raw_frames = _slice_horizontal_sheet(px, fw, fh)
                if raw_frames:
                    sprite.width, sprite.height = fw, fh
                    sprite.raw_states["idle"] = raw_frames
                    sprite.states["idle"] = [render_rgba_to_halfblocks(f) for f in raw_frames]
                    sprite.name_states["idle"] = [f"{sheet_name}#{i + 1}" for i in range(len(raw_frames))]
                    return sprite
            except Exception as exc:
                sprite.error = str(exc)
                return sprite

    # Mode 2: Explicit state -> PNG file list
    states_cfg = manifest.get("states")
    if isinstance(states_cfg, dict) and states_cfg:
        for state_name, files in states_cfg.items():
            if not isinstance(files, list):
                continue
            raw_list: list[RgbaGrid] = []
            ansi_list: list[list[str]] = []
            name_list: list[str] = []
            for fname in files:
                fpath = agent_dir / str(fname)
                if not fpath.is_file():
                    continue
                try:
                    w, h, px = decode_png_rgba(fpath)
                    if sprite.width == 0:
                        sprite.width, sprite.height = w, h
                    raw_list.append(px)
                    ansi_list.append(render_rgba_to_halfblocks(px))
                    name_list.append(fpath.name)
                except Exception as exc:
                    sprite.error = str(exc)
            if raw_list:
                sprite.raw_states[str(state_name)] = raw_list
                sprite.states[str(state_name)] = ansi_list
                sprite.name_states[str(state_name)] = name_list
        if sprite.has_frames:
            return sprite

    # Mode 3: Auto-discover sorted *.png files
    raw_auto: list[RgbaGrid] = []
    ansi_auto: list[list[str]] = []
    name_auto: list[str] = []
    for fpath in sorted(agent_dir.glob("*.png")):
        try:
            w, h, px = decode_png_rgba(fpath)
            if sprite.width == 0:
                sprite.width, sprite.height = w, h
            raw_auto.append(px)
            ansi_auto.append(render_rgba_to_halfblocks(px))
            name_auto.append(fpath.name)
        except Exception as exc:
            sprite.error = str(exc)
    if raw_auto:
        sprite.raw_states["idle"] = raw_auto
        sprite.states["idle"] = ansi_auto
        sprite.name_states["idle"] = name_auto

    return sprite


def sprites_dir_signature(sprites_dir: Path) -> tuple[tuple[str, str, int], ...]:
    """Cheap directory fingerprint for detecting newly added/updated PNGs during 2s polling."""
    sig: list[tuple[str, str, int]] = []
    for key in AGENT_ORDER:
        agent_dir = sprites_dir / key
        if not agent_dir.is_dir():
            continue
        for fpath in sorted(agent_dir.iterdir()):
            if fpath.is_file() and (fpath.suffix.lower() == ".png" or fpath.name == "sprite.json"):
                try:
                    sig.append((key, fpath.name, fpath.stat().st_mtime_ns))
                except OSError:
                    pass
    return tuple(sig)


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
        17: f"{ANSI_DIM}{'drop transparent PNG(s) into:':^{inner}}{ANSI_RESET}",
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
    graphics_mode: str = "halfblock",
    pixel_scale: int | None = None,
) -> tuple[list[str], str | None]:
    """Compose the 32-row stage plus optional Sixel/Kitty graphics overlay payload.

    Returns `(lines, graphic_payload)`. When `graphic_payload` is non-None, the left
    48 columns of `lines` are blank spaces so the caller can position the cursor at
    the stage origin and emit `graphic_payload` cleanly without disturbing right-side text.
    """
    sprite = sprites.get(active_key) or LoadedSprite(key=active_key, name=active_key.title(), archetype="")
    frames = sprite.frames_for(mood)
    fname, fw, fh, f_pos, f_total = sprite.frame_info(mood, frame_index)
    use_graphic = graphics_mode in ("sixel", "kitty") and sprite.has_frames
    eff_scale = pixel_scale if pixel_scale is not None else default_pixel_scale(fw or sprite.width, fh or sprite.height)

    graphic_payload: str | None = None
    if use_graphic:
        graphic_payload = sprite.graphic_payload(graphics_mode, mood, frame_index, eff_scale)

    # Reserve the bottom row of the left stage for the active image filename caption.
    caption_line = " " * STAGE_COLS
    if fname:
        raw_cap = f"{fname} ({fw}x{fh} · {f_pos}/{f_total})"
        if len(raw_cap) > STAGE_COLS:
            raw_cap = raw_cap[: STAGE_COLS - 1] + "…"
        caption_line = f"{ANSI_BOLD}{ANSI_WHITE}{raw_cap:^{STAGE_COLS}}{ANSI_RESET}"

    img_rows = STAGE_ROWS - 1  # top 31 rows for image, row 32 for filename caption
    if graphic_payload:
        portrait = [" " * STAGE_COLS for _ in range(img_rows)] + [caption_line]
    elif frames:
        raw_portrait = frames[frame_index % len(frames)]
        if len(raw_portrait) < img_rows:
            pad_top = (img_rows - len(raw_portrait)) // 2
            pad_bot = img_rows - len(raw_portrait) - pad_top
            blank = " " * STAGE_COLS
            raw_portrait = ([blank] * pad_top) + raw_portrait + ([blank] * pad_bot)
        else:
            raw_portrait = raw_portrait[:img_rows]
        portrait = [*raw_portrait, caption_line]
    else:
        portrait = _placeholder_portrait(active_key)

    meta = AGENT_META.get(active_key, {"label": active_key.title(), "archetype": "", "accent": ANSI_CYAN})
    accent = meta["accent"]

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

    while len(right) < STAGE_ROWS - 4:
        right.append("")

    if sprite.has_frames:
        if graphic_payload:
            out_w = fw * eff_scale
            out_h = fh * eff_scale
            right.append(f"{ANSI_BRIGHT_CYAN}{graphics_mode} {eff_scale}x ({out_w}x{out_h}px){ANSI_RESET}")
        else:
            mode_tag = "mosaic ██" if (fw <= MOSAIC_MAX_W and fh <= MOSAIC_MAX_H) else "half ▀"
            right.append(f"{ANSI_DIM}{fw}x{fh} {mode_tag}{ANSI_RESET}")
        interval_s = 1.0 / sprite.fps if sprite.fps > 0 else 2.0
        right.append(f"{ANSI_DIM}poll: {interval_s:.1f}s · {f_pos}/{f_total}{ANSI_RESET}")
    elif sprite.error:
        right.append(f"{ANSI_BRIGHT_RED}err: {sprite.error[:27]}{ANSI_RESET}")
        right.append("")
    else:
        right.append(f"{ANSI_DIM}render: {graphics_mode}{ANSI_RESET}")
        right.append(f"{ANSI_DIM}sprite: awaiting PNG{ANSI_RESET}")

    right.append(f"{ANSI_DIM}[G] mode  [+/-] scale  [N] next{ANSI_RESET}")
    right.append(f"{ANSI_DIM}[1-3] girl · [Tab] switch{ANSI_RESET}")

    composed: list[str] = []
    for row in range(STAGE_ROWS):
        r_text = right[row] if row < len(right) else ""
        composed.append(f" {portrait[row]}  {r_text}")
    return composed, graphic_payload
