"""Community-standard Aseprite JSON atlas loader/packer and Tier-1 multi-track LayeredAnimator.

Architecture (Asset + Controller Separation):
- Asset layer: `sprites.png` + `sprites.json` (100% standard Aseprite JSON array/hash format
  with `frame`, `trimmed`, `spriteSourceSize`, `sourceSize`, `duration`, `meta.frameTags`,
  and `meta.layers` — directly importable by Godot, Unity, Phaser, PixiJS, and Aseprite).
- Behavior layer: `animator.json` (`pixel-animator-v1`) referencing `frameTags` across
  independent parallel tracks (`random`, `loop`, `state`) with `replace` or `over` compositing.

Designed with zero heavy dependencies (Python stdlib + Pillow only) so both `asset-preview`
and external TUI/desktop runtimes such as `QuotaHUD` can share this module verbatim.

Pillow is resolved through `pillow_support` and is an optional runtime dependency:
importing this module never fails on a bare interpreter. The two entry points that
decode or composite pixels (`SpriteAtlas.load` and `pack_aseprite_atlas`) raise
`PillowUnavailableError` instead, which callers degrade to a placeholder.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pillow_support import Image, require_pillow

MIN_DURATION_MS = 30
MAX_DURATION_MS = 60_000


@dataclass(frozen=True)
class Rect:
    """Integer rectangle `{x, y, w, h}` matching Aseprite JSON geometry."""

    x: int
    y: int
    w: int
    h: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Rect:
        return cls(
            x=int(data["x"]),
            y=int(data["y"]),
            w=int(data["w"]),
            h=int(data["h"]),
        )

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


@dataclass(frozen=True)
class AtlasFrame:
    """One decoded frame slice from an Aseprite-compatible sprite atlas."""

    index: int
    filename: str
    image: Image.Image
    frame_rect: Rect
    sprite_source_size: Rect
    source_size: tuple[int, int]
    trimmed: bool
    duration_ms: int


@dataclass(frozen=True)
class FrameTag:
    """Named animation slice from `meta.frameTags`."""

    name: str
    start: int
    end: int
    direction: str = "forward"


@dataclass
class SpriteAtlas:
    """Standard Aseprite JSON (`json-array` or `json-hash`) sprite atlas."""

    json_path: Path
    image_path: Path
    canvas_size: tuple[int, int]
    frames: list[AtlasFrame]
    frames_by_name: dict[str, AtlasFrame]
    tags: dict[str, FrameTag]
    layers: list[dict[str, Any]]

    @classmethod
    def load(cls, atlas_json_path: Path) -> SpriteAtlas:
        """Load an Aseprite-compatible JSON atlas and slice all RGBA frames.

        Raises:
            PillowUnavailableError: If Pillow is not installed.
        """
        require_pillow()
        resolved = atlas_json_path.resolve()
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Atlas JSON root must be an object: {resolved}")

        meta = raw.get("meta")
        if not isinstance(meta, dict) or not isinstance(meta.get("image"), str):
            raise ValueError(f"Atlas JSON missing `meta.image`: {resolved}")

        image_path = (resolved.parent / meta["image"]).resolve()
        if not image_path.is_file():
            raise FileNotFoundError(f"Atlas image not found: {image_path}")

        with Image.open(image_path) as sheet_handle:
            sheet = sheet_handle.convert("RGBA")

        raw_frames = raw.get("frames")
        entries: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_frames, list):
            for idx, item in enumerate(raw_frames):
                if isinstance(item, dict):
                    fname = str(item.get("filename") or f"frame_{idx}")
                    entries.append((fname, item))
        elif isinstance(raw_frames, dict):
            for fname, item in raw_frames.items():
                if isinstance(item, dict):
                    entries.append((str(fname), item))
        else:
            raise ValueError(f"Atlas JSON `frames` must be a list or object: {resolved}")

        if not entries:
            raise ValueError(f"Atlas JSON has zero frames: {resolved}")

        frames: list[AtlasFrame] = []
        frames_by_name: dict[str, AtlasFrame] = {}
        canvas_size = (0, 0)

        for idx, (fname, item) in enumerate(entries):
            frect = Rect.from_dict(item["frame"])
            src_size_raw = item.get("sourceSize")
            if isinstance(src_size_raw, dict):
                src_w, src_h = int(src_size_raw["w"]), int(src_size_raw["h"])
            else:
                src_w, src_h = frect.w, frect.h
            if canvas_size == (0, 0):
                canvas_size = (src_w, src_h)

            sss_raw = item.get("spriteSourceSize")
            if isinstance(sss_raw, dict):
                sss = Rect.from_dict(sss_raw)
            else:
                sss = Rect(0, 0, frect.w, frect.h)

            trimmed = bool(item.get("trimmed", False))
            dur = max(
                MIN_DURATION_MS,
                min(MAX_DURATION_MS, int(round(item.get("duration", 100)))),
            )
            crop = sheet.crop((frect.x, frect.y, frect.x + frect.w, frect.y + frect.h))
            af = AtlasFrame(
                index=idx,
                filename=fname,
                image=crop,
                frame_rect=frect,
                sprite_source_size=sss,
                source_size=(src_w, src_h),
                trimmed=trimmed,
                duration_ms=dur,
            )
            frames.append(af)
            frames_by_name[fname] = af

        tags: dict[str, FrameTag] = {}
        raw_tags = meta.get("frameTags")
        if isinstance(raw_tags, list):
            for t in raw_tags:
                if isinstance(t, dict) and isinstance(t.get("name"), str):
                    name = t["name"]
                    start = int(t.get("from", 0))
                    end = int(t.get("to", start))
                    direction = str(t.get("direction") or "forward").lower()
                    tags[name] = FrameTag(
                        name=name, start=start, end=end, direction=direction
                    )

        raw_layers = meta.get("layers")
        layers = [
            dict(layer) for layer in raw_layers if isinstance(layer, dict)
        ] if isinstance(raw_layers, list) else []

        return cls(
            json_path=resolved,
            image_path=image_path,
            canvas_size=canvas_size,
            frames=frames,
            frames_by_name=frames_by_name,
            tags=tags,
            layers=layers,
        )

    def get_frame(self, key: str | int) -> AtlasFrame:
        """Resolve a frame by filename, single-frame tag name, or integer index."""
        if isinstance(key, int):
            return self.frames[key]
        if key in self.frames_by_name:
            return self.frames_by_name[key]
        if key in self.tags:
            tag = self.tags[key]
            return self.frames[tag.start]
        raise KeyError(f"Frame or tag not found in atlas {self.json_path.name}: {key!r}")

    def get_tag_frames(self, tag_name: str) -> list[AtlasFrame]:
        """Return ordered frames for a named `frameTags` entry (or single frame by filename)."""
        if tag_name in self.tags:
            tag = self.tags[tag_name]
            seq = self.frames[tag.start : tag.end + 1]
            if tag.direction == "reverse":
                return list(reversed(seq))
            if tag.direction == "pingpong" and len(seq) > 2:
                return seq + list(reversed(seq[1:-1]))
            return list(seq)
        if tag_name in self.frames_by_name:
            return [self.frames_by_name[tag_name]]
        raise KeyError(f"Tag not found in atlas {self.json_path.name}: {tag_name!r}")


@dataclass
class ClipChoice:
    """Weighted clip choice referencing an Aseprite `frameTags` name."""

    tag: str
    weight: float
    frames: list[AtlasFrame]


@dataclass
class AnimatorTrack:
    """One independent animation track inside a `LayeredAnimator`."""

    track_id: str
    z_index: int
    blend: str  # "replace" or "over"
    mode: str  # "random", "loop", or "state"
    clips: list[ClipChoice] = field(default_factory=list)
    interval_ms: tuple[int, int] = (2500, 5500)
    repeat_chance: float = 0.0
    repeat_gap_ms: int = 140
    loop_pause_ms: int = 0
    states: dict[str, list[AtlasFrame] | None] = field(default_factory=dict)
    active_state: str | None = None

    # Mutable runtime playback cursor
    active_clip_tag: str | None = None
    active_frames: list[AtlasFrame] | None = None
    frame_index: int = 0
    elapsed_ms: float = 0.0
    cooldown_ms: float = 0.0
    pending_repeat_tag: str | None = None

    def current_frame(self) -> AtlasFrame | None:
        if not self.active_frames:
            return None
        return self.active_frames[self.frame_index % len(self.active_frames)]

    def signature(self) -> tuple[Any, ...]:
        frame = self.current_frame()
        return (self.track_id, frame.index if frame is not None else -1)

    def status_label(self) -> str:
        if self.mode == "state":
            return f"{self.track_id}:{self.active_state or 'idle'}"
        if self.active_frames and self.active_clip_tag:
            return (
                f"{self.track_id}:{self.active_clip_tag}"
                f"[{self.frame_index + 1}/{len(self.active_frames)}]"
            )
        return f"{self.track_id}:idle"

    def _current_duration_ms(self) -> int:
        if not self.active_frames:
            return MIN_DURATION_MS
        idx = self.frame_index % len(self.active_frames)
        dur = max(MIN_DURATION_MS, self.active_frames[idx].duration_ms)
        if self.mode == "loop" and self.loop_pause_ms > 0 and idx == len(self.active_frames) - 1:
            return dur + self.loop_pause_ms
        return dur

    def remaining_ms(self) -> float | None:
        if self.mode == "state":
            if self.active_frames and len(self.active_frames) > 1:
                return max(0.0, float(self._current_duration_ms()) - self.elapsed_ms)
            return None
        if self.active_frames:
            return max(0.0, float(self._current_duration_ms()) - self.elapsed_ms)
        if self.mode == "random" and self.clips:
            return max(0.0, self.cooldown_ms)
        return None

    def _pick_clip(self, rng: random.Random, preferred_tag: str | None = None) -> ClipChoice | None:
        if not self.clips:
            return None
        if preferred_tag is not None:
            for c in self.clips:
                if c.tag == preferred_tag:
                    return c
        weights = [max(0.001, c.weight) for c in self.clips]
        return rng.choices(self.clips, weights=weights, k=1)[0]

    def _schedule_next_cooldown(self, rng: random.Random) -> None:
        lo, hi = self.interval_ms
        self.cooldown_ms = float(rng.randint(lo, max(lo, hi)))

    def trigger(self, rng: random.Random, clip_tag: str | None = None) -> bool:
        """Immediately start playing a clip on this track."""
        chosen = self._pick_clip(rng, preferred_tag=clip_tag)
        if chosen is None or not chosen.frames:
            return False
        self.active_clip_tag = chosen.tag
        self.active_frames = chosen.frames
        self.frame_index = 0
        self.elapsed_ms = 0.0
        self.cooldown_ms = 0.0
        self.pending_repeat_tag = None
        return True

    def set_state(self, state_name: str) -> bool:
        """Switch a `state`-mode track to a named expression/clip."""
        if self.mode != "state" or state_name not in self.states:
            return False
        if self.active_state == state_name:
            return False
        self.active_state = state_name
        self.active_frames = self.states[state_name]
        self.active_clip_tag = state_name if self.active_frames else None
        self.frame_index = 0
        self.elapsed_ms = 0.0
        return True

    def advance(self, delta_ms: float, rng: random.Random) -> bool:
        """Advance track clock; return True if active frame changed."""
        if delta_ms <= 0:
            return False

        # State track: only advances if current state holds a multi-frame animation.
        if self.mode == "state":
            if not self.active_frames or len(self.active_frames) <= 1:
                return False
            self.elapsed_ms += delta_ms
            changed = False
            while self.elapsed_ms >= self._current_duration_ms():
                self.elapsed_ms -= self._current_duration_ms()
                self.frame_index = (self.frame_index + 1) % len(self.active_frames)
                changed = True
            return changed

        # Loop track: loops continuously with optional `loop_pause_ms`.
        if self.mode == "loop":
            if not self.active_frames:
                return False
            self.elapsed_ms += delta_ms
            changed = False
            while self.elapsed_ms >= self._current_duration_ms():
                self.elapsed_ms -= self._current_duration_ms()
                self.frame_index = (self.frame_index + 1) % len(self.active_frames)
                changed = True
            return changed

        # Random track: alternates between idle cooldown and playing one weighted clip.
        if not self.clips:
            return False

        changed = False
        remaining = delta_ms
        while remaining > 0:
            if self.active_frames is None:
                if remaining < self.cooldown_ms:
                    self.cooldown_ms -= remaining
                    break
                remaining -= self.cooldown_ms
                self.cooldown_ms = 0.0
                chosen = self._pick_clip(rng, preferred_tag=self.pending_repeat_tag)
                self.pending_repeat_tag = None
                if chosen is None or not chosen.frames:
                    self._schedule_next_cooldown(rng)
                    break
                self.active_clip_tag = chosen.tag
                self.active_frames = chosen.frames
                self.frame_index = 0
                self.elapsed_ms = 0.0
                changed = True
            else:
                dur = float(self._current_duration_ms())
                need = dur - self.elapsed_ms
                if remaining < need:
                    self.elapsed_ms += remaining
                    break
                remaining -= need
                self.elapsed_ms = 0.0
                next_idx = self.frame_index + 1
                if next_idx < len(self.active_frames):
                    self.frame_index = next_idx
                    changed = True
                else:
                    # Clip finished -> return to base frame (idle) and schedule next trigger.
                    finished_tag = self.active_clip_tag
                    self.active_frames = None
                    self.active_clip_tag = None
                    self.frame_index = 0
                    changed = True
                    if (
                        finished_tag is not None
                        and self.repeat_chance > 0.0
                        and rng.random() < self.repeat_chance
                    ):
                        self.pending_repeat_tag = finished_tag
                        self.cooldown_ms = float(max(MIN_DURATION_MS, self.repeat_gap_ms))
                    else:
                        self._schedule_next_cooldown(rng)
        return changed


class LayeredAnimator:
    """Multi-track runtime compositor backed by a standard Aseprite atlas (`sprites.json`)."""

    def __init__(
        self,
        *,
        config_path: Path,
        atlas: SpriteAtlas,
        base_frame: AtlasFrame,
        tracks: list[AnimatorTrack],
        base_variants: list[tuple[str, Image.Image]] | None = None,
        base_variant_interval_ms: int = 0,
        seed: int | None = None,
    ) -> None:
        self.config_path = config_path
        self.atlas = atlas
        self.base_frame = base_frame
        self.tracks = sorted(tracks, key=lambda t: t.z_index)
        self._rng = random.Random(seed)
        self._base_variants: list[tuple[str, Image.Image]] = list(base_variants) if base_variants else []
        self._base_variant_index: int = 0
        self._base_variant_interval_ms: int = max(0, int(base_variant_interval_ms))
        self._base_variant_elapsed_ms: float = 0.0
        self._base_canvas = (
            self._base_variants[0][1] if self._base_variants else self._render_base_canvas()
        )
        self._compose_cache_sig: tuple[Any, ...] | None = None
        self._compose_cache_img: Image.Image | None = None

        # Stagger initial random cooldowns cleanly so tracks feel alive within ~0.6-2.5s of launch.
        for idx, track in enumerate(self.tracks):
            if track.mode == "random" and track.clips:
                lo, hi = track.interval_ms
                initial_hi = max(500, min(hi, int(lo * 0.85) + idx * 450))
                initial_lo = max(350, min(initial_hi, 550 + idx * 350))
                track.cooldown_ms = float(self._rng.randint(initial_lo, initial_hi))

    def _render_base_canvas(self) -> Image.Image:
        w, h = self.atlas.canvas_size
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sss = self.base_frame.sprite_source_size
        canvas.paste(self.base_frame.image, (sss.x, sss.y))
        return canvas

    @property
    def size(self) -> tuple[int, int]:
        return self.atlas.canvas_size

    @classmethod
    def load(cls, animator_json_path: Path, *, seed: int | None = None) -> LayeredAnimator:
        """Load `animator.json` (`pixel-animator-v1`) and its referenced Aseprite `sprites.json`."""
        resolved = animator_json_path.resolve()
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Animator JSON root must be an object: {resolved}")

        atlas_rel = raw.get("atlas")
        if not isinstance(atlas_rel, str) or not atlas_rel.strip():
            raise ValueError(f"Animator JSON missing `atlas` path: {resolved}")

        atlas = SpriteAtlas.load((resolved.parent / atlas_rel).resolve())
        base_key = raw.get("base_frame", 0)
        base_frame = atlas.get_frame(base_key)

        tracks: list[AnimatorTrack] = []
        for idx, spec in enumerate(raw.get("tracks", [])):
            if not isinstance(spec, dict):
                continue
            track_id = str(spec.get("id") or f"track_{idx + 1}")
            z_index = int(spec.get("z_index", (idx + 1) * 10))
            blend = str(spec.get("blend") or "replace").strip().lower()
            if blend not in ("replace", "over"):
                blend = "replace"
            mode = str(spec.get("mode") or "random").strip().lower()
            if mode not in ("random", "loop", "state"):
                mode = "random"

            clips: list[ClipChoice] = []
            for c_spec in spec.get("clips", []):
                if isinstance(c_spec, str):
                    tag_name = c_spec
                    weight = 1.0
                elif isinstance(c_spec, dict) and isinstance(c_spec.get("tag"), str):
                    tag_name = c_spec["tag"]
                    weight = float(c_spec.get("weight", 1.0))
                else:
                    continue
                clips.append(
                    ClipChoice(
                        tag=tag_name,
                        weight=weight,
                        frames=atlas.get_tag_frames(tag_name),
                    )
                )

            iv_raw = spec.get("interval_ms")
            if (
                isinstance(iv_raw, list)
                and len(iv_raw) == 2
                and all(isinstance(v, (int, float)) for v in iv_raw)
            ):
                lo = max(MIN_DURATION_MS, int(round(iv_raw[0])))
                hi = max(lo, min(MAX_DURATION_MS, int(round(iv_raw[1]))))
                interval_ms = (lo, hi)
            else:
                interval_ms = (2500, 5500)

            repeat_chance = max(0.0, min(0.95, float(spec.get("repeat_chance", 0.0))))
            repeat_gap_ms = max(MIN_DURATION_MS, int(round(spec.get("repeat_gap_ms", 140))))
            loop_pause_ms = max(0, min(MAX_DURATION_MS, int(round(spec.get("loop_pause_ms", 0)))))

            states: dict[str, list[AtlasFrame] | None] = {}
            active_state: str | None = None
            active_frames: list[AtlasFrame] | None = None
            active_clip_tag: str | None = None

            if mode == "state" and isinstance(spec.get("states"), dict):
                for st_name, st_tag in spec["states"].items():
                    if st_tag is None:
                        states[str(st_name)] = None
                    elif isinstance(st_tag, str):
                        states[str(st_name)] = atlas.get_tag_frames(st_tag)
                default_st = str(spec.get("default") or next(iter(states), "idle"))
                if default_st in states:
                    active_state = default_st
                    active_frames = states[default_st]
                    active_clip_tag = default_st if active_frames else None
            elif mode == "loop" and clips:
                active_clip_tag = clips[0].tag
                active_frames = clips[0].frames

            tracks.append(
                AnimatorTrack(
                    track_id=track_id,
                    z_index=z_index,
                    blend=blend,
                    mode=mode,
                    clips=clips,
                    interval_ms=interval_ms,
                    repeat_chance=repeat_chance,
                    repeat_gap_ms=repeat_gap_ms,
                    loop_pause_ms=loop_pause_ms,
                    states=states,
                    active_state=active_state,
                    active_clip_tag=active_clip_tag,
                    active_frames=active_frames,
                )
            )

        base_variants: list[tuple[str, Image.Image]] = []
        raw_variants = raw.get("base_variants")
        if isinstance(raw_variants, list):
            for entry in raw_variants:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                vpath = (resolved.parent / entry).resolve()
                if not vpath.is_file():
                    raise FileNotFoundError(f"Base variant image not found: {vpath}")
                with Image.open(vpath) as handle:
                    rgba = handle.convert("RGBA")
                base_variants.append((vpath.name, rgba))

        raw_v_iv = raw.get("base_variant_interval_ms", 0)
        base_variant_interval_ms = 0
        if isinstance(raw_v_iv, (int, float)) and raw_v_iv > 0:
            base_variant_interval_ms = max(
                MIN_DURATION_MS, min(MAX_DURATION_MS, int(round(raw_v_iv)))
            )

        return cls(
            config_path=resolved,
            atlas=atlas,
            base_frame=base_frame,
            tracks=tracks,
            base_variants=base_variants,
            base_variant_interval_ms=base_variant_interval_ms,
            seed=seed,
        )

    def state_signature(self) -> tuple[Any, ...]:
        """Hashable visual signature across base variant and all tracks (ideal key for LRU Sixel caching)."""
        track_sigs = tuple(track.signature() for track in self.tracks)
        if self._base_variants:
            return (("base_variant", self._base_variant_index), *track_sigs)
        return track_sigs

    def next_deadline_ms(self) -> float | None:
        """Milliseconds until the soonest track or base variant transitions to a new visual state."""
        deadlines = [
            rem for track in self.tracks if (rem := track.remaining_ms()) is not None
        ]
        if len(self._base_variants) > 1 and self._base_variant_interval_ms > 0:
            deadlines.append(
                max(0.0, float(self._base_variant_interval_ms) - self._base_variant_elapsed_ms)
            )
        return min(deadlines) if deadlines else None

    def advance(self, delta_ms: float) -> bool:
        """Advance base variant timer and all independent tracks by `delta_ms`; return True if visual state changed."""
        changed = False
        if delta_ms > 0 and len(self._base_variants) > 1 and self._base_variant_interval_ms > 0:
            self._base_variant_elapsed_ms += delta_ms
            while self._base_variant_elapsed_ms >= self._base_variant_interval_ms:
                self._base_variant_elapsed_ms -= self._base_variant_interval_ms
                self._base_variant_index = (self._base_variant_index + 1) % len(self._base_variants)
                self._base_canvas = self._base_variants[self._base_variant_index][1]
                changed = True
        for track in self.tracks:
            if track.advance(delta_ms, self._rng):
                changed = True
        return changed

    def cycle_base_variant(self) -> str | None:
        """Switch to the next configured raw base image in `base_variants`."""
        if len(self._base_variants) <= 1:
            return None
        self._base_variant_index = (self._base_variant_index + 1) % len(self._base_variants)
        self._base_variant_elapsed_ms = 0.0
        name, img = self._base_variants[self._base_variant_index]
        self._base_canvas = img
        return f"base -> {name}"

    def trigger_track(self, track_id: str, clip_tag: str | None = None) -> bool:
        """Immediately trigger a clip on the named track (e.g., on external HUD event)."""
        for track in self.tracks:
            if track.track_id == track_id:
                return track.trigger(self._rng, clip_tag=clip_tag)
        return False

    def trigger_all_random(self) -> bool:
        """Trigger every idle random track once (useful for manual interactive testing)."""
        changed = False
        for track in self.tracks:
            if track.mode == "random" and track.clips:
                if track.trigger(self._rng):
                    changed = True
        return changed

    def set_state(self, track_id: str, state_name: str) -> bool:
        """Set the active state on a `state`-mode track."""
        for track in self.tracks:
            if track.track_id == track_id:
                return track.set_state(state_name)
        return False

    def cycle_state_tracks(self) -> str | None:
        """Cycle the first `state`-mode track (or raw `base_variants` if present); returns label if changed."""
        for track in self.tracks:
            if track.mode == "state" and len(track.states) > 1:
                names = list(track.states.keys())
                cur_idx = names.index(track.active_state) if track.active_state in names else 0
                nxt = names[(cur_idx + 1) % len(names)]
                if track.set_state(nxt):
                    return f"{track.track_id} -> {nxt}"
        return self.cycle_base_variant()

    def compose(self) -> Image.Image:
        """Composite active tracks onto the base RGBA canvas (cached by visual signature)."""
        sig = self.state_signature()
        if self._compose_cache_sig == sig and self._compose_cache_img is not None:
            return self._compose_cache_img

        canvas = self._base_canvas.copy()
        for track in self.tracks:
            frame = track.current_frame()
            if frame is None:
                continue
            sss = frame.sprite_source_size
            if track.blend == "over":
                canvas.alpha_composite(frame.image, (sss.x, sss.y))
            else:
                # Region replace overwrites previous pixels including newly transparent pixels (zero ghosting).
                canvas.paste(frame.image, (sss.x, sss.y))

        self._compose_cache_sig = sig
        self._compose_cache_img = canvas
        return canvas

    def status_summary(self) -> str:
        """Compact human-readable status string of active base variant and tracks for preview footers."""
        parts: list[str] = []
        if self._base_variants:
            vname = self._base_variants[self._base_variant_index][0]
            parts.append(f"{vname} [{self._base_variant_index + 1}/{len(self._base_variants)}]")
        parts.extend(track.status_label() for track in self.tracks)
        return " | ".join(parts)


@dataclass(frozen=True)
class AtlasFrameInput:
    """One frame input to `pack_aseprite_atlas` (either full-size or already cropped to `region`)."""

    filename: str
    image: Image.Image
    duration_ms: int = 100
    region: Rect | None = None  # If set and image is full-size, crops to region and marks trimmed=True


def pack_aseprite_atlas(
    *,
    out_dir: Path,
    canvas_size: tuple[int, int],
    frames_in: list[AtlasFrameInput],
    frame_tags: list[dict[str, Any]],
    layers: list[dict[str, Any]],
    image_name: str = "sprites.png",
    json_name: str = "sprites.json",
    app_name: str = "luvmagi-PixelAssetWorkshop",
    app_version: str = "0.1.0",
    max_row_width: int = 1536,
    padding: int = 2,
) -> tuple[Path, Path]:
    """Shelf-pack RGBA frames into a lossless PNG atlas + 100% standard Aseprite JSON (`json-array`).

    Raises:
        PillowUnavailableError: If Pillow is not installed.
    """
    require_pillow()
    out_dir.mkdir(parents=True, exist_ok=True)
    src_w, src_h = canvas_size

    prepared: list[tuple[AtlasFrameInput, Image.Image, Rect, bool]] = []
    for item in frames_in:
        rgba = item.image.convert("RGBA")
        if item.region is not None:
            r = item.region
            if rgba.size == (src_w, src_h):
                cropped = rgba.crop((r.x, r.y, r.x + r.w, r.y + r.h))
            elif rgba.size == (r.w, r.h):
                cropped = rgba
            else:
                raise ValueError(
                    f"Frame {item.filename} size {rgba.size} matches neither canvas {canvas_size} nor region {(r.w, r.h)}"
                )
            trimmed = (r.x, r.y, r.w, r.h) != (0, 0, src_w, src_h)
            prepared.append((item, cropped, r, trimmed))
        else:
            r = Rect(0, 0, rgba.width, rgba.height)
            prepared.append((item, rgba, r, False))

    # Simple deterministic shelf packer (preserves exact input frame index order for frameTags!)
    placements: list[tuple[int, int]] = []
    cur_x = 0
    cur_y = 0
    row_h = 0
    atlas_w = 0
    for _, crop_img, _, _ in prepared:
        fw, fh = crop_img.size
        if cur_x > 0 and cur_x + fw > max_row_width:
            cur_x = 0
            cur_y += row_h + padding
            row_h = 0
        placements.append((cur_x, cur_y))
        cur_x += fw + padding
        row_h = max(row_h, fh)
        atlas_w = max(atlas_w, cur_x - padding)
    atlas_h = cur_y + row_h

    atlas_img = Image.new("RGBA", (max(1, atlas_w), max(1, atlas_h)), (0, 0, 0, 0))
    json_frames: list[dict[str, Any]] = []

    for (item, crop_img, sss, trimmed), (px, py) in zip(prepared, placements):
        atlas_img.paste(crop_img, (px, py))
        fw, fh = crop_img.size
        json_frames.append(
            {
                "filename": item.filename,
                "frame": {"x": px, "y": py, "w": fw, "h": fh},
                "rotated": False,
                "trimmed": trimmed,
                "spriteSourceSize": sss.to_dict(),
                "sourceSize": {"w": src_w, "h": src_h},
                "duration": int(item.duration_ms),
            }
        )

    image_path = out_dir / image_name
    json_path = out_dir / json_name
    atlas_img.save(image_path, format="PNG")

    payload = {
        "frames": json_frames,
        "meta": {
            "app": app_name,
            "version": app_version,
            "image": image_name,
            "format": "RGBA8888",
            "size": {"w": atlas_img.width, "h": atlas_img.height},
            "scale": "1",
            "frameTags": frame_tags,
            "layers": layers,
        },
    }
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return image_path, json_path
