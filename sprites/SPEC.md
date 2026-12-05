# Character Asset Specification (`pixel-animator-v1` + Aseprite Atlas)

`QuotaHUD` uses a lightweight pure-Python + Pillow multi-track runtime (`animator.py`: `SpriteAtlas` & `LayeredAnimator`) to drive living pixel-art mascots with independent random animations (`ears`, `eyes`) and event-driven expressions (`mouth`).

## 1. Directory Layout

Place each agent's standard 3-file `pixel-animator-v1` bundle(s) under `sprites/<agent>/`. Multi-state agents organize each pose (`idle/`, `tired/`, ...) in its own subfolder; a legacy single-bundle `sprites/<agent>/animator.json` is still supported as `idle`:

```text
sprites/
├── gemini/              # Heterochromia Catgirl
│   ├── idle/            # Default state (`ears`, `eyes`, `mouth`)
│   │   ├── sprites.png
│   │   ├── sprites.json
│   │   └── animator.json
│   └── tired/           # Near-cap state (`tired_motion`)
│       ├── sprites.png
│       ├── sprites.json
│       └── animator.json
├── codex/               # Dragon-Horn Girl
└── claude/              # Long-Hair Orange Girl
    ├── idle/            # Default state (`ornament`, `eyes`, `brooch`)
    │   ├── sprites.png
    │   ├── sprites.json
    │   └── animator.json
    └── tired/           # Near-cap state (`tired_motion`)
        ├── sprites.png
        ├── sprites.json
        └── animator.json
```

Known pose subfolders (`idle`, `tired`, `happy`, `working`, `sleep`) are auto-discovered; backup/scratch subfolders (e.g., `bk/`) are ignored. Pressing **`[R]`** in the TUI hot-reloads all character bundles without restarting the window.

## 2. Asset & Controller Contract

### `sprites.png` + `sprites.json` (Standard Aseprite Atlas)

- Strictly follows Aseprite's JSON export format: `frame`, `rotated`, `trimmed`, `spriteSourceSize`, `sourceSize`, `duration`, `meta.frameTags`, `meta.layers`.
- Recommended native master canvas: **`384 x 512 px`** (`4x` exact multiple of the **`96 x 128`** logical pixel grid) with transparent background (`alpha < 128`) and a clean quantized palette (<= 248 opaque colors for exact lossless Sixel encoding).
- Local region patches (ears, eyes, mouth) should be trimmed to their exact `spriteSourceSize` bounding boxes to keep atlas size minimal (~35-50 KiB).

### `animator.json` (`pixel-animator-v1`)

```json
{
  "schema_version": 1,
  "format": "pixel-animator-v1",
  "atlas": "sprites.json",
  "base_frame": "base",
  "tracks": [
    {
      "id": "ears",
      "z_index": 10,
      "blend": "replace",
      "mode": "random",
      "interval_ms": [2400, 5600],
      "clips": [
        {"tag": "ear_a_plus", "weight": 0.65},
        {"tag": "ear_b1_lag", "weight": 0.35}
      ]
    },
    {
      "id": "eyes",
      "z_index": 20,
      "blend": "replace",
      "mode": "random",
      "interval_ms": [1800, 4400],
      "repeat_chance": 0.22,
      "repeat_gap_ms": 140,
      "clips": [
        {"tag": "blink_soft", "weight": 0.70},
        {"tag": "blink_happy", "weight": 0.20},
        {"tag": "blink_classic", "weight": 0.10}
      ]
    },
    {
      "id": "mouth",
      "z_index": 30,
      "blend": "replace",
      "mode": "state",
      "default": "idle",
      "states": {
        "idle": null,
        "happy_fang": "mouth_m4_fang",
        "happy_open": "mouth_m3_open",
        "soft_smile": "mouth_c010_soft"
      }
    }
  ]
}
```

- **`blend: "replace"`**: Overwrites the patch's exact `spriteSourceSize` rectangle, including newly transparent pixels, guaranteeing zero ghosting when ears fold or expressions switch.
- **`blend: "over"`**: Alpha-composites floating overlays (e.g., blush, sparkles) on top of lower tracks.

## 3. Terminal Rendering & Performance Rules

- **Scaling**: Strictly `Image.Resampling.NEAREST` using integer multiples of `96x128` (`192x256`, `288x384`, `384x512`) toggled with **`[+]` / `[-]`** — zero mixels.
- **Sixel (`P2=0`)**: Overwrites the raster rectangle atomically using dark background register `#0` inside synchronized output (`\x1b[?2026h...\x1b[?2026l`) for flicker-free animation.
- **LRU Frame Cache**: Encoded Sixel / Kitty / Halfblock payloads are cached in an `OrderedDict` (max `128` entries) keyed by `(mode, target_w, target_h, active_pose, *rig.state_signature())`.
- **Quota-Driven Poses**: When an agent reaches `Near Cap` (`5h >= 85%` or `7d >= 90%`) and has a `tired/` bundle, the stage automatically switches to `tired` (`[tired·auto]`) and returns to `idle` once quota resets.
- **Interactive Hotkeys**: `[P]` toggles/locks poses (`auto` / `idle` / `tired`), `[M]` cycles `state`-mode expressions (e.g. `mouth`), `[T]` or `[Space]` triggers random tracks on demand, `[R]` reloads bundles and triggers a character-aware refresh reaction.
