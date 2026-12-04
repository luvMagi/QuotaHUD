# QuotaHUD

Zero-dependency, cross-platform (Windows + Linux / Arch) Python TUI & CLI for tracking **5-hour** and **7-day** subscription quota pacing across **Antigravity (`agy`)**, **Codex (`codex`)**, and **Claude Code (`claude`)** — built to help multi-subscription developers actually *use up* their paid weekly quotas instead of leaving value on the table.

## Features

- **Zero external dependencies**: Pure Python 3.11+ standard library only (`subprocess`, `json`, `struct`, `zlib`, `ctypes`). No `uv`, no `pip`, no Pillow.
- **100% official local interfaces (zero ban / 429 risk)**:
  | CLI | Data Source | Notes |
  | --- | --- | --- |
  | `agy` | `agy usage --json` | Live official CLI subcommand (Gemini pool; skips small 3P pool) |
  | `codex` | `codex app-server` (`account/rateLimits/read`) | Live official JSON-RPC; falls back to `~/.codex/sessions/**/*.jsonl` |
  | `claude` | Official `statusLine` hook -> `~/.cache/quotahud/claude.json` | Passive capture from Claude Code stdin; never calls unofficial OAuth endpoints or reads credentials |
- **3-Signal Aviation Pacing HUD (Fixed `USED %`)**:
  - `█` — **Current used %** (green within pace, yellow ahead of pace, red near cap)
  - `│` — **Target pace line** (where you should be right now to finish 100% by reset)
  - `▒◆` / `»` — **Projected end-of-window usage** at your current burn rate (magenta `▒◆ USE!` = lagging behind pace, go burn it; yellow `» fast` = ahead of pace, with exact projected `est N%`)
  - Early-window guard (`5h < 20m` or `7d < 6h` with `< 15%` used) shows `early` to prevent false spikes.
- **Fleet Sustainability (`FLEET(3)`) & `>> USE NEXT:` Coach**:
  - Computes combined 5h & 7d continuous-subscription sustainability across all 3 pools plus the earliest staggered refill countdown.
  - Highlights expiring 5h surpluses and untouched/lagging 7d quotas so you know which agent to switch to next.
- **Instant-Open TUI + Borderless Draggable Window**:
  - Opens immediately from the last local snapshot (`~/.cache/quotahud/last_snapshot.json`) without querying CLIs until you press **`[R]`**.
  - On Windows (`86x50`), launches a fixed-size borderless Windows Terminal window you can drag from anywhere inside the client area, automatically remembering its last coordinates.
- **Built-In Pixel-Art Mascot Stage**:
  - Pure-stdlib 8-bit PNG decoder renders `48x64` transparent portrait sprites (3:4 half-block `▀`, 3,072 sharp TrueColor pixels) or `<= 24x32` chunky `██` mosaic icons with multi-frame flicker-free animation and mood-reactive dialogue.
  - Drop custom sprites for `gemini`, `codex`, and `claude` into `sprites/<agent>/` and press `[R]` to hot-reload. See [`sprites/SPEC.md`](sprites/SPEC.md).

## Usage

```bash
# One-shot print (queries all 3 CLIs and updates local snapshot)
python quotahud.py

# Interactive TUI (instant open; [R] Refresh, [1-3]/[Tab] Character, [Q] Quit)
python quotahud.py --tui

# Machine-readable JSON output (for Waybar / scripts)
python quotahud.py --json
```

## Windows Setup

Requires Windows Terminal (`wt.exe`) and Python 3.11+ on `PATH`:

```powershell
.\install-windows.ps1
```

This creates a Desktop shortcut (`QuotaHUD.lnk`) and wires the official Claude Code `statusLine` hook into `~/.claude/settings.json`. Pass `-SkipClaudeHook` to leave Claude settings untouched, or `-Quake` for a drop-down Quake window.

## Linux (Arch) Setup

```bash
bash ./install-linux.sh
```

This links `~/.local/bin/quotahud`, creates `~/.local/share/applications/quotahud.desktop`, and wires the official Claude Code `statusLine` hook. `launch-linux.sh` auto-detects `kitty`, `alacritty`, `foot`, `ghostty`, `wezterm`, `konsole`, `gnome-terminal`, and `xterm` with fixed `86x50` borderless flags.

For tiling WMs such as Hyprland:

```ini
windowrulev2 = float, title:^(QuotaHUD)$
windowrulev2 = size 720 880, title:^(QuotaHUD)$
```

## Tests

Zero dependencies — run with Python's standard library:

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
