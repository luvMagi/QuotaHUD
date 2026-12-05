"""Multi-track `pixel-animator-v1` character stage and terminal graphics renderer.

Loads standard 3-file Aseprite + `pixel-animator-v1` bundles under `sprites/<agent>/`:
- Multi-state layout: `sprites/<agent>/<pose>/` (`idle/`, `tired/`, ...)
- Legacy single-state layout: `sprites/<agent>/` (mapped to `idle`)
Each bundle contains:
- `sprites.png`   (lossless packed RGBA atlas)
- `sprites.json`  (standard Aseprite `json-array` / `json-hash` atlas metadata)
- `animator.json` (`pixel-animator-v1` independent parallel tracks)

Supported terminal graphics backends (auto-detected, overridable at launch with `--graphics`):
- `sixel`:     Real monitor pixels via Sixel (`P2=0` overwrite-bg for zero flicker)
- `kitty`:     Lossless 32-bit RGBA via Kitty Graphics Protocol (`\x1b_G...\x1b\\`)
- `halfblock`: Universal TrueColor Unicode fallback (`▀`/`▄`)

All image resizing uses `Image.Resampling.NEAREST` with integer multiples of the
`96x128` logical pixel grid (`192x256`, `288x384`, `384x512`) to prevent mixels.

Pillow is an optional runtime dependency (see `pillow_support`). Without it no rig
loads and every agent falls back to the Placeholder Card, so the quota HUD above
the stage keeps working on a bare interpreter.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any
import zlib

from animator import LayeredAnimator
import i18n
from pillow_support import (
    PILLOW_AVAILABLE,
    PILLOW_INSTALL_COMMAND,
    PILLOW_MISSING_REASON,
    Image,
)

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
KNOWN_POSES: tuple[str, ...] = ("idle", "tired", "happy", "working", "sleep")
DEFAULT_POSE = "idle"
TIRED_MOODS: frozenset[str] = frozenset(
    {
        "cap",
        "all_cap",
        "exhausted_7d",
        "exhausted_5h",
        "cap_7d",
        "cap_5h",
        "pose_locked_tired",
    }
)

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
STAGE_RIGHT_COL = STAGE_COLS + 4  # 1-based terminal column where the right info panel begins

# Integer multiples of the 96x128 logical pixel grid to eliminate mixels.
LOGICAL_GRID_W = 96
LOGICAL_GRID_H = 128
GRAPHIC_SIZE_PRESETS: tuple[tuple[int, int], ...] = (
    (192, 256),  # 2x logical grid
    (288, 384),  # 3x logical grid
    (384, 512),  # 4x logical grid (native master size)
)
DEFAULT_SIZE_PRESET_INDEX = 2

MAX_FRAME_CACHE_ENTRIES = 128
DEFAULT_SIXEL_BG: tuple[int, int, int] = (12, 12, 12)  # matches dark terminal bg for P2=0 overwrite


def detect_graphics_mode(preferred: str = "auto") -> str:
    """Resolve the best supported terminal graphics backend (`sixel`, `kitty`, or `halfblock`)."""
    choice = (preferred or os.environ.get("QUOTAHUD_GRAPHICS") or "auto").strip().lower()
    if choice in ("sixel", "kitty", "halfblock"):
        return choice

    term = os.environ.get("TERM", "").lower()
    term_prog = os.environ.get("TERM_PROGRAM", "").lower()
    if (
        os.environ.get("KITTY_WINDOW_ID")
        or term in ("xterm-kitty", "xterm-ghostty")
        or term_prog in ("ghostty", "wezterm")
    ):
        return "kitty"
    if os.environ.get("WT_SESSION") or term.startswith("foot") or term_prog == "mlterm":
        return "sixel"
    return "halfblock"


def resolve_target_size(preset_index: int) -> tuple[int, int]:
    """Clamp `preset_index` and return the corresponding integer-multiple `(w, h)` size."""
    clamped = max(0, min(len(GRAPHIC_SIZE_PRESETS) - 1, int(preset_index)))
    return GRAPHIC_SIZE_PRESETS[clamped]


def resize_nearest(image: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    """Resize an RGBA image strictly via `Image.Resampling.NEAREST` (zero mixels)."""
    rgba = image.convert("RGBA")
    if rgba.size == target_size:
        return rgba
    return rgba.resize(target_size, Image.Resampling.NEAREST)


def _detect_integer_logical_grid(
    rgba: Image.Image,
    target_size: tuple[int, int],
) -> tuple[Image.Image, int]:
    """Exploit exact `96x128` logical-grid pixel art for ultra-fast lossless Sixel RLE.

    If both source and target are exact integer multiples of `96x128` and downscaling
    to `96x128` reproduces the source bit-for-bit, encode at `96x128` with RLE `scale`.
    Otherwise fall back to `scale=1` at the exact `NEAREST`-resized `target_size`.
    """
    tw, th = target_size
    sw, sh = rgba.size
    if (
        tw % LOGICAL_GRID_W == 0
        and th % LOGICAL_GRID_H == 0
        and (tw // LOGICAL_GRID_W) == (th // LOGICAL_GRID_H)
        and (tw // LOGICAL_GRID_W) >= 2
        and sw % LOGICAL_GRID_W == 0
        and sh % LOGICAL_GRID_H == 0
    ):
        logical = rgba.resize((LOGICAL_GRID_W, LOGICAL_GRID_H), Image.Resampling.NEAREST)
        if sw == LOGICAL_GRID_W and sh == LOGICAL_GRID_H:
            return logical, tw // LOGICAL_GRID_W
        if logical.resize((sw, sh), Image.Resampling.NEAREST).tobytes() == rgba.tobytes():
            return logical, tw // LOGICAL_GRID_W
    return resize_nearest(rgba, target_size), 1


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


def _build_sixel_palette(
    rgba: Image.Image,
    *,
    budget: int,
    color_offset: int,
) -> tuple[list[tuple[int, int, int]], list[list[int]]]:
    """Map opaque pixels (`alpha >= 128`) to palette registers starting at `color_offset`."""
    w, h = rgba.size
    raw = rgba.tobytes()
    stride = w * 4

    unique: dict[tuple[int, int, int], int] = {}
    rows_rgba: list[list[tuple[int, int, int, int]]] = []
    exceeded = False

    for y in range(h):
        base = y * stride
        row: list[tuple[int, int, int, int]] = []
        for x in range(0, stride, 4):
            r = raw[base + x]
            g = raw[base + x + 1]
            b = raw[base + x + 2]
            a = raw[base + x + 3]
            row.append((r, g, b, a))
            if a >= 128 and not exceeded:
                rgb = (r, g, b)
                if rgb not in unique:
                    if len(unique) >= budget:
                        exceeded = True
                    else:
                        unique[rgb] = len(unique) + color_offset
        rows_rgba.append(row)

    if not exceeded:
        palette = [rgb for rgb, _ in sorted(unique.items(), key=lambda kv: kv[1])]
        idx_grid = [
            [unique[(r, g, b)] if a >= 128 else 0 for r, g, b, a in row]
            for row in rows_rgba
        ]
        return palette, idx_grid

    # Fallback: Pillow median-cut quantization without dithering (pure Pillow, zero NumPy).
    quantized = rgba.convert("RGB").quantize(
        colors=budget,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    raw_pal = quantized.getpalette() or []
    q_bytes = quantized.tobytes()
    max_q = 0
    idx_grid = []
    for y in range(h):
        row_rgba = rows_rgba[y]
        row_q_off = y * w
        idx_row: list[int] = []
        for x in range(w):
            if row_rgba[x][3] >= 128:
                qi = q_bytes[row_q_off + x]
                if qi > max_q:
                    max_q = qi
                idx_row.append(qi + color_offset)
            else:
                idx_row.append(0)
        idx_grid.append(idx_row)

    used_count = min(budget, max_q + 1)
    palette = [
        (raw_pal[i * 3], raw_pal[i * 3 + 1], raw_pal[i * 3 + 2])
        for i in range(used_count)
    ]
    return palette, idx_grid


def encode_image_to_sixel(
    image: Image.Image,
    *,
    target_size: tuple[int, int] | None = None,
    opaque_bg: tuple[int, int, int] = DEFAULT_SIXEL_BG,
    max_colors: int = 248,
) -> str:
    """Encode an RGBA Pillow image to a flicker-free `P2=0` Sixel escape sequence.

    Uses `P2=0` with color register `#0` set to `opaque_bg` so every animation frame
    atomically overwrites previous pixels (including newly transparent ear-fold regions)
    without erasing the terminal cells first.
    """
    rgba = image.convert("RGBA")
    if rgba.width <= 0 or rgba.height <= 0:
        return ""

    out_size = target_size if target_size is not None else rgba.size
    work_img, scale = _detect_integer_logical_grid(rgba, out_size)
    src_w, src_h = work_img.size
    out_w = src_w * scale
    out_h = src_h * scale

    budget = max(2, max_colors - 1)
    palette, idx_grid = _build_sixel_palette(work_img, budget=budget, color_offset=1)
    if not palette:
        return ""

    full_palette = [opaque_bg, *palette]
    # Explicitly emit register #0 for every transparent pixel across the full `out_w x out_h`
    # raster (including empty top/bottom bands and right margins) so terminals like Windows
    # Terminal never leave edge/corner ghosting from previous animation frames.
    parts: list[str] = [f'\x1bP0;0q"1;1;{out_w};{out_h}']
    for c_idx, (r, g, b) in enumerate(full_palette):
        parts.append(f"#{c_idx};2;{round(r * 100 / 255)};{round(g * 100 / 255)};{round(b * 100 / 255)}")

    for band_y in range(0, out_h, 6):
        band_rows: list[list[int]] = []
        active_colors: set[int] = set()
        for bit in range(6):
            py = band_y + bit
            if py >= out_h:
                break
            src_row = idx_grid[py // scale]
            band_rows.append(src_row)
            active_colors.update(src_row)

        if not active_colors:
            parts.append("-")
            continue

        ordered_colors = sorted(active_colors)
        last_pos = len(ordered_colors) - 1
        for pos, cid in enumerate(ordered_colors):
            masks = [0] * src_w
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
            sep = "-" if pos == last_pos else "$"
            parts.append(f"#{cid}{_sixel_rle(chars, scale)}{sep}")

    parts.append("\x1b\\")
    return "".join(parts)


def encode_image_to_kitty(
    image: Image.Image,
    *,
    target_size: tuple[int, int] | None = None,
) -> str:
    """Encode an RGBA Pillow image to a lossless zlib-compressed Kitty Graphics payload."""
    rgba = image.convert("RGBA")
    if rgba.width <= 0 or rgba.height <= 0:
        return ""
    if target_size is not None and rgba.size != target_size:
        rgba = resize_nearest(rgba, target_size)

    width, height = rgba.size
    b64 = base64.b64encode(zlib.compress(rgba.tobytes(), level=6)).decode("ascii")
    chunk_size = 4096
    chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)]
    out: list[str] = []
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            out.append(f"\x1b_Ga=T,f=32,s={width},v={height},o=z,q=2,C=1,m={more};{chunk}\x1b\\")
        else:
            out.append(f"\x1b_Gm={more};{chunk}\x1b\\")
    return "".join(out)


def render_image_to_halfblocks(
    image: Image.Image,
    *,
    max_cols: int = STAGE_COLS,
    max_rows: int = STAGE_ROWS - 1,
) -> list[str]:
    """Render an RGBA Pillow image into centered TrueColor ANSI half-block (`▀`/`▄`) lines."""
    rgba = image.convert("RGBA")
    src_w, src_h = rgba.size
    if src_w <= 0 or src_h <= 0:
        return []

    max_h = max(2, max_rows * 2)
    scale = min(max_cols / src_w, max_h / src_h)
    new_w = max(2, int(round(src_w * scale)))
    new_h = max(2, int(round(src_h * scale)))
    if new_h % 2 == 1:
        new_h = max(2, new_h - 1)
    if (new_w, new_h) != (src_w, src_h):
        rgba = rgba.resize((new_w, new_h), Image.Resampling.NEAREST)

    raw = rgba.tobytes()
    stride = new_w * 4
    pad_left = max(0, (max_cols - new_w) // 2)
    pad_right = max(0, max_cols - new_w - pad_left)
    left_str = " " * pad_left
    right_str = " " * pad_right

    lines: list[str] = []
    for y in range(0, new_h, 2):
        top_off = y * stride
        bot_off = (y + 1) * stride
        parts: list[str] = [left_str] if pad_left else []
        last_style = ""
        for x in range(0, stride, 4):
            r1, g1, b1, a1 = raw[top_off + x], raw[top_off + x + 1], raw[top_off + x + 2], raw[top_off + x + 3]
            r2, g2, b2, a2 = raw[bot_off + x], raw[bot_off + x + 1], raw[bot_off + x + 2], raw[bot_off + x + 3]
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


class GraphicFrameCache:
    """Bounded `OrderedDict` LRU cache for encoded Sixel / Kitty / Halfblock payloads."""

    def __init__(self, maxsize: int = MAX_FRAME_CACHE_ENTRIES) -> None:
        self.maxsize = max(1, int(maxsize))
        self._store: OrderedDict[tuple[Any, ...], str | list[str]] = OrderedDict()
        self.hits: int = 0
        self.misses: int = 0

    def get(self, key: tuple[Any, ...]) -> str | list[str] | None:
        val = self._store.get(key)
        if val is not None:
            self._store.move_to_end(key)
            self.hits += 1
        return val

    def put(self, key: tuple[Any, ...], value: str | list[str]) -> None:
        self.misses += 1
        self._store[key] = value
        self._store.move_to_end(key)
        while len(self._store) > self.maxsize:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        return len(self._store)


@dataclass
class LoadedCharacter:
    """One agent mascot backed by one or more `pixel-animator-v1` `LayeredAnimator` poses."""

    key: str
    name: str
    archetype: str
    rigs: dict[str, LayeredAnimator] = field(default_factory=dict)
    active_pose: str = DEFAULT_POSE
    error: str | None = None
    pose_errors: dict[str, str] = field(default_factory=dict)
    cache: GraphicFrameCache = field(default_factory=lambda: GraphicFrameCache(MAX_FRAME_CACHE_ENTRIES))

    @property
    def rig(self) -> LayeredAnimator | None:
        return self.rigs.get(self.active_pose)

    @rig.setter
    def rig(self, value: LayeredAnimator | None) -> None:
        if value is None:
            self.rigs.pop(self.active_pose, None)
        else:
            self.rigs[self.active_pose] = value

    @property
    def has_rig(self) -> bool:
        return self.rig is not None

    @property
    def available_poses(self) -> tuple[str, ...]:
        return tuple(self.rigs.keys())

    def has_pose(self, pose: str) -> bool:
        return pose in self.rigs

    def set_pose(self, pose: str) -> bool:
        """Switch active pose rig if available; returns True if pose changed."""
        if pose not in self.rigs or pose == self.active_pose:
            return False
        self.active_pose = pose
        return True

    def resolve_pose_for_mood(self, mood: str) -> str:
        """Map a HUD mood ID to the best available pose (`tired` or `idle`)."""
        if mood in TIRED_MOODS and "tired" in self.rigs:
            return "tired"
        if DEFAULT_POSE in self.rigs:
            return DEFAULT_POSE
        return next(iter(self.rigs), DEFAULT_POSE)

    @property
    def canvas_size(self) -> tuple[int, int]:
        rig = self.rig
        return rig.size if rig is not None else (0, 0)

    def state_signature(self) -> tuple[Any, ...]:
        rig = self.rig
        if rig is None:
            return ()
        return (self.active_pose, *rig.state_signature())

    def status_summary(self) -> str:
        rig = self.rig
        return rig.status_summary() if rig is not None else ""

    def next_deadline_ms(self) -> float | None:
        rig = self.rig
        return rig.next_deadline_ms() if rig is not None else None

    def advance(self, delta_ms: float) -> bool:
        rig = self.rig
        return rig.advance(delta_ms) if rig is not None else False

    def set_state(self, track_id: str, state_name: str) -> bool:
        rig = self.rig
        return rig.set_state(track_id, state_name) if rig is not None else False

    def trigger_track(self, track_id: str, clip_tag: str | None = None) -> bool:
        rig = self.rig
        return rig.trigger_track(track_id, clip_tag=clip_tag) if rig is not None else False

    def trigger_all_random(self) -> bool:
        rig = self.rig
        return rig.trigger_all_random() if rig is not None else False

    def cycle_state_tracks(self) -> str | None:
        rig = self.rig
        return rig.cycle_state_tracks() if rig is not None else None

    def trigger_refresh_reaction(self) -> bool:
        """Trigger a character- and pose-appropriate reaction on HUD refresh.

        Returns True if a temporary `mouth` expression was activated and should auto-revert.
        """
        rig = self.rig
        if rig is None:
            return False

        if self.active_pose == "tired":
            if not rig.trigger_track("tired_motion"):
                rig.trigger_all_random()
            return False

        mouth_activated = rig.set_state("mouth", "happy_fang")
        triggered = False
        for track_id in ("ears", "brooch", "ornament"):
            if rig.trigger_track(track_id):
                triggered = True
        if not triggered and not mouth_activated:
            rig.trigger_all_random()
        return mouth_activated

    def render_payload(
        self,
        *,
        graphics_mode: str,
        target_size: tuple[int, int],
    ) -> tuple[str | list[str] | None, bool]:
        """Return `(encoded_payload, cache_hit)` using `(mode, w, h, state_signature())`."""
        rig = self.rig
        if rig is None:
            return None, True

        cache_key = (graphics_mode, target_size[0], target_size[1], self.state_signature())
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached, True

        composed = rig.compose()
        if graphics_mode == "sixel":
            payload: str | list[str] = encode_image_to_sixel(composed, target_size=target_size)
        elif graphics_mode == "kitty":
            payload = encode_image_to_kitty(composed, target_size=target_size)
        else:
            payload = render_image_to_halfblocks(composed)

        self.cache.put(cache_key, payload)
        return payload, False


def load_agent_character(
    agent_key: str,
    sprites_dir: Path,
    *,
    seed: int | None = None,
) -> LoadedCharacter:
    """Load one agent's `pixel-animator-v1` pose rig(s) from `sprites/<agent>/`.

    Discovers known pose subfolders (`idle/`, `tired/`, ...) first, falling back to
    legacy single-bundle `sprites/<agent>/animator.json` for `idle`. Non-pose folders
    such as `bk/` or `source/` are intentionally ignored.

    Without Pillow installed no rig can be decoded, so the character is returned
    rig-less with `error` set and the stage renders its Placeholder Card.
    """
    meta = AGENT_META.get(agent_key, {"label": agent_key.title(), "archetype": "Agent"})
    char = LoadedCharacter(key=agent_key, name=meta["label"], archetype=meta["archetype"])
    if not PILLOW_AVAILABLE:
        char.error = PILLOW_MISSING_REASON
        return char

    agent_dir = sprites_dir / agent_key

    for idx, pose in enumerate(KNOWN_POSES):
        pose_anim = agent_dir / pose / "animator.json"
        if not pose_anim.is_file():
            continue
        pose_seed = (seed + idx) if seed is not None else None
        try:
            char.rigs[pose] = LayeredAnimator.load(pose_anim, seed=pose_seed)
        except Exception as exc:
            char.pose_errors[pose] = str(exc)

    if DEFAULT_POSE not in char.rigs:
        root_anim = agent_dir / "animator.json"
        if root_anim.is_file():
            try:
                idle_rig = LayeredAnimator.load(root_anim, seed=seed)
                char.rigs = {DEFAULT_POSE: idle_rig, **char.rigs}
            except Exception as exc:
                char.pose_errors.setdefault(DEFAULT_POSE, str(exc))

    if char.rigs:
        char.active_pose = DEFAULT_POSE if DEFAULT_POSE in char.rigs else next(iter(char.rigs))
    elif char.pose_errors:
        char.error = next(iter(char.pose_errors.values()))
    return char


def load_all_characters(sprites_dir: Path) -> dict[str, LoadedCharacter]:
    """Load all configured agent characters (`gemini`, `codex`, `claude`)."""
    return {key: load_agent_character(key, sprites_dir) for key in AGENT_ORDER}


def _placeholder_portrait(
    agent_key: str,
    *,
    lang: str = i18n.DEFAULT_LANG,
    missing_pillow: bool = False,
) -> list[str]:
    """Build a clean 48x32 placeholder card when an agent has no renderable rig.

    Args:
        agent_key: Agent the card stands in for (`gemini`, `codex`, `claude`).
        lang: UI language for the card's hint lines.
        missing_pillow: Show the Pillow install hint instead of the "drop a
            `pixel-animator-v1` bundle here" hint, for when the bundle may well
            exist but no rig could be decoded.

    Returns:
        `STAGE_ROWS` lines of framed, ANSI-styled placeholder card.
    """
    meta = AGENT_META.get(agent_key, {"label": agent_key.title(), "archetype": "Agent", "accent": ANSI_CYAN})
    accent = meta["accent"]
    archetype = i18n.get_character_archetype(agent_key, lang) or meta["archetype"]
    w = STAGE_COLS
    inner = w - 2
    if missing_pillow:
        hint_top = i18n.t("stage.placeholder.no_pillow", lang)
        hint_cmd = PILLOW_INSTALL_COMMAND
        hint_bottom = i18n.t("stage.placeholder.no_pillow_hint", lang)
    else:
        hint_top = i18n.t("stage.placeholder.hint1", lang)
        hint_cmd = f"sprites/{agent_key}/"
        hint_bottom = i18n.t("stage.placeholder.hint3", lang)
    lines: list[str] = [f"{ANSI_DIM}┌{'─' * inner}┐{ANSI_RESET}"]
    center_rows = {
        11: f"{ANSI_BOLD}{accent}{i18n.pad_center(meta['label'].upper(), inner)}{ANSI_RESET}",
        13: f"{ANSI_DIM}{i18n.pad_center(i18n.truncate_display(archetype, inner), inner)}{ANSI_RESET}",
        16: f"{ANSI_DIM}{i18n.pad_center(i18n.truncate_display(hint_top, inner), inner)}{ANSI_RESET}",
        17: f"{ANSI_WHITE}{i18n.pad_center(i18n.truncate_display(hint_cmd, inner), inner)}{ANSI_RESET}",
        19: f"{ANSI_DIM}{i18n.pad_center(i18n.truncate_display(hint_bottom, inner), inner)}{ANSI_RESET}",
    }
    for row in range(1, STAGE_ROWS - 1):
        content = center_rows.get(row, " " * inner)
        lines.append(f"{ANSI_DIM}│{ANSI_RESET}{content}{ANSI_DIM}│{ANSI_RESET}")
    lines.append(f"{ANSI_DIM}└{'─' * inner}┘{ANSI_RESET}")
    return lines


def _wrap_text(text: str, width: int) -> list[str]:
    """Display-width-aware word and CJK character wrapper for speech bubble text."""
    return i18n.wrap_display(text, width)


@dataclass
class StageRenderResult:
    """Rendered lower stage lines plus optional graphic overlay and cache metadata."""

    lines: list[str]
    right_lines: list[str]
    caption_line: str
    graphic_payload: str | None
    cache_hit: bool
    target_size: tuple[int, int]
    state_sig: tuple[Any, ...]


def render_stage_lines(
    *,
    active_key: str,
    characters: dict[str, LoadedCharacter],
    headline: str,
    speech: str,
    detail: str,
    graphics_mode: str = "halfblock",
    size_preset_index: int = DEFAULT_SIZE_PRESET_INDEX,
    pose_mode: str = "auto",
    lang: str = i18n.DEFAULT_LANG,
) -> StageRenderResult:
    """Compose the 32-row stage plus optional Sixel/Kitty payload from `LayeredAnimator`."""
    char = characters.get(active_key) or LoadedCharacter(
        key=active_key, name=active_key.title(), archetype=""
    )
    target_size = resolve_target_size(size_preset_index)
    payload, cache_hit = char.render_payload(graphics_mode=graphics_mode, target_size=target_size)
    graphic_payload = payload if isinstance(payload, str) and payload else None
    halfblock_lines = payload if isinstance(payload, list) else None

    caption_line = " " * STAGE_COLS
    if char.has_rig:
        raw_cap = i18n.truncate_display(char.status_summary() or "base:idle", STAGE_COLS)
        caption_line = f"{ANSI_DIM}{i18n.pad_center(raw_cap, STAGE_COLS)}{ANSI_RESET}"

    img_rows = STAGE_ROWS - 1
    if graphic_payload:
        portrait = [" " * STAGE_COLS for _ in range(img_rows)] + [caption_line]
    elif halfblock_lines:
        raw_portrait = list(halfblock_lines)
        if len(raw_portrait) < img_rows:
            pad_top = (img_rows - len(raw_portrait)) // 2
            pad_bot = img_rows - len(raw_portrait) - pad_top
            blank = " " * STAGE_COLS
            raw_portrait = ([blank] * pad_top) + raw_portrait + ([blank] * pad_bot)
        else:
            raw_portrait = raw_portrait[:img_rows]
        portrait = [*raw_portrait, caption_line]
    else:
        portrait = _placeholder_portrait(active_key, lang=lang, missing_pillow=not PILLOW_AVAILABLE)

    meta = AGENT_META.get(active_key, {"label": active_key.title(), "archetype": "", "accent": ANSI_CYAN})
    accent = meta["accent"]
    archetype = i18n.get_character_archetype(active_key, lang) or char.archetype

    tabs: list[str] = []
    for idx, key in enumerate(AGENT_ORDER, start=1):
        lbl = AGENT_META[key]["label"]
        loaded = characters[key].has_rig if key in characters else False
        dot = "*" if loaded else ""
        if key == active_key:
            tabs.append(f"{ANSI_BOLD}{AGENT_META[key]['accent']}[{idx}]{lbl}{dot}{ANSI_RESET}")
        else:
            tabs.append(f"{ANSI_DIM}[{idx}]{lbl}{dot}{ANSI_RESET}")

    bubble_w = 29
    wrapped = _wrap_text(speech, bubble_w)[:5]

    pose_badge = ""
    if char.has_rig and (len(char.available_poses) > 1 or char.active_pose != DEFAULT_POSE):
        pose_lbl = i18n.t(f"stage.pose.{char.active_pose}", lang)
        if pose_lbl.startswith("stage.pose."):
            pose_lbl = char.active_pose
        mode_key = "stage.pose_mode.auto" if pose_mode == "auto" else "stage.pose_mode.lock"
        mode_tag = i18n.t(mode_key, lang)
        badge_color = ANSI_BRIGHT_YELLOW if char.active_pose == "tired" else ANSI_CYAN
        pose_badge = f"  {badge_color}[{pose_lbl}·{mode_tag}]{ANSI_RESET}"

    right: list[str] = [
        " ".join(tabs),
        f"{ANSI_DIM}{'─' * 33}{ANSI_RESET}",
        f"{ANSI_BOLD}{accent}{char.name}{ANSI_RESET}{pose_badge}",
        f"{ANSI_DIM}{i18n.truncate_display(archetype, 33)}{ANSI_RESET}",
        "",
        f"{ANSI_BOLD}{ANSI_WHITE}{i18n.truncate_display(headline, 33)}{ANSI_RESET}",
        f"{ANSI_DIM}{i18n.truncate_display(detail, 33)}{ANSI_RESET}",
        "",
        f"{ANSI_DIM}╭{'─' * (bubble_w + 2)}╮{ANSI_RESET}",
    ]
    for line in wrapped:
        padded_line = i18n.pad_right(i18n.truncate_display(line, bubble_w), bubble_w)
        right.append(f"{ANSI_DIM}│{ANSI_RESET} {ANSI_WHITE}{padded_line}{ANSI_RESET} {ANSI_DIM}│{ANSI_RESET}")
    right.append(f"{ANSI_DIM}╰{'─' * (bubble_w + 2)}╯{ANSI_RESET}")

    while len(right) < STAGE_ROWS - 5:
        right.append("")

    if char.has_rig:
        if graphic_payload:
            tw, th = target_size
            grid_mult = tw // LOGICAL_GRID_W if tw % LOGICAL_GRID_W == 0 else 1
            right.append(f"{ANSI_BRIGHT_CYAN}{graphics_mode} {grid_mult}x ({tw}x{th}px){ANSI_RESET}")
        else:
            cw, ch = char.canvas_size
            right.append(f"{ANSI_DIM}halfblock ▀ ({cw}x{ch}){ANSI_RESET}")
        right.append(
            f"{ANSI_DIM}lru: {len(char.cache)}/{char.cache.maxsize} · hits {char.cache.hits}{ANSI_RESET}"
        )
    elif char.error:
        right.append(f"{ANSI_BRIGHT_RED}err: {i18n.truncate_display(char.error, 27)}{ANSI_RESET}")
        right.append("")
    else:
        right.append(f"{ANSI_DIM}render: {graphics_mode}{ANSI_RESET}")
        right.append(f"{ANSI_DIM}{i18n.truncate_display(i18n.t('stage.telemetry.awaiting', lang), 33)}{ANSI_RESET}")

    right.append(f"{ANSI_DIM}{i18n.truncate_display(i18n.t('stage.keys.row1', lang), 33)}{ANSI_RESET}")
    right.append(f"{ANSI_DIM}{i18n.truncate_display(i18n.t('stage.keys.row2', lang), 33)}{ANSI_RESET}")
    right.append(f"{ANSI_DIM}{i18n.truncate_display(i18n.t('stage.keys.row3', lang), 33)}{ANSI_RESET}")

    while len(right) < STAGE_ROWS:
        right.append("")

    composed: list[str] = []
    for row in range(STAGE_ROWS):
        composed.append(f" {portrait[row]}  {right[row]}")

    return StageRenderResult(
        lines=composed,
        right_lines=right[:STAGE_ROWS],
        caption_line=caption_line,
        graphic_payload=graphic_payload,
        cache_hit=cache_hit,
        target_size=target_size,
        state_sig=char.state_signature(),
    )
