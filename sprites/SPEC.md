# Sprite Asset Specification for QuotaHUD

`quotahud.py` decodes PNG files directly using Python's standard library (`struct` + `zlib`,
zero Pillow or third-party dependencies) and renders them as 24-bit TrueColor half-block
pixel art (`▀`, 1 terminal cell = 1px wide x 2px tall).

## 1. Directory Layout

Place each agent's assets in its dedicated folder under `sprites/`:

```text
sprites/
├── gemini/      # Heterochromia Catgirl
│   ├── sprite.json
│   ├── idle_01.png
│   └── idle_02.png
├── codex/       # Dragon-Horn Girl
└── claude/      # Long-Hair Orange Girl
```

Pressing `[R]` in the TUI hot-reloads all sprites without restarting the window.

## 2. Image Format Contract (For Your External Pixel-Art Pipeline)

| Property | Requirement | Notes |
| --- | --- | --- |
| **Container** | Standard **8-bit non-interlaced PNG** | Supports RGBA (type 6), RGB (type 2), Indexed PLTE + tRNS (type 3, e.g. Aseprite export), and Grayscale (types 0/4) |
| **Recommended Size (Anime Portrait ⭐)** | **`48 x 64 px`** (3:4 portrait, even height) | Native 1:1 half-block **`▀` mode** (`48 cols x 32 rows` = **3,072 sharp pixels**, zero rescaling, fits `86x50` window with breathing room) |
| **Chunky Retro Icon Mode** | **`24 x 32 px`** (or `24 x 24 px`) | Auto-renders in chunky full-block `██` mode (`1px = 2 cols x 1 row`) for bold 8-bit chibi icons |
| **Transparency** | **Transparent background required** (`alpha < 128`) | Cutout character floats directly on the terminal background with zero white box |
| **Visual Style Tip** | Quantized hard-edge limited palette (4–5 monochrome body tones + vivid color accents for eyes, hairpin, horns, ribbon; no soft anti-aliased blur) | Keeps `48x64` pixel portraits razor-sharp in dark terminals |

## 3. Animation Formats (Pick Either)

### Option A: Frame Sequence PNGs (Recommended, Simplest)

Drop numbered PNGs plus an optional `sprite.json`:

```json
{
  "name": "Gemini",
  "archetype": "Heterochromia Catgirl",
  "fps": 4.0,
  "states": {
    "idle": ["idle_01.png", "idle_02.png", "idle_03.png", "idle_04.png"],
    "use":  ["use_01.png", "use_02.png"],
    "fast": ["fast_01.png", "fast_02.png"],
    "cap":  ["cap_01.png", "cap_02.png"]
  }
}
```

- Supported mood state keys (driven automatically by live quota): `idle`, `use`, `fast`, `cap`.
- Any missing mood key gracefully falls back to `idle`.
- Even without `sprite.json`, all sorted `*.png` files in `sprites/<agent>/` auto-play as `idle` at `4.0 fps`.

### Option B: Horizontal Sprite Sheet PNG (Aseprite-Friendly)

Export a single horizontal strip (e.g. `192 x 64 px` for 4 frames) with `sprite.json`:

```json
{
  "name": "Codex",
  "archetype": "Dragon-Horn Girl",
  "sheet": "sheet.png",
  "frame_width": 48,
  "frame_height": 64,
  "fps": 4.0
}
```
