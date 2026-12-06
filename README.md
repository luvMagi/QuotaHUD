# QuotaHUD

Lightweight, cross-platform (Windows + Linux / Arch) Python TUI & CLI for tracking **5-hour** and **7-day** subscription quota pacing and permanent token history across **Gemini (`agy`)**, **Codex (`codex`)**, and **Claude (`claude`)** — with a live multi-track pixel-art mascot stage (`pixel-animator-v1` + Aseprite Atlas).

![QuotaHUD main TUI](docs/assets/promo-tui-main.png)

![QuotaHUD showcase](docs/assets/promo-8slot-showcase-compact.gif)

Development is governed by the five-article [Development Constitution](docs/CONSTITUTION.md), in precedence order: never endangering an account, security, bounded storage, performance, portability.

## Features

- **Minimal dependencies**: Python 3.11+ standard library only. **Pillow is optional** (`pip install pillow`) and needed solely for multi-track pixel-art compositing — without it the quota HUD runs unchanged and the mascot stage degrades to a Placeholder Card telling you how to enable it. Zero NumPy, zero heavy UI frameworks.
- **100% official local interfaces (zero ban / 429 risk)**:
  | CLI | Data Source | Notes |
  | --- | --- | --- |
  | `Gemini` (`agy`) | `agy usage --json` | Live official CLI subcommand (Gemini pool; skips small 3P pool) |
  | `Codex` (`codex`) | `codex app-server` (`account/rateLimits/read`) | Live official JSON-RPC; falls back to `~/.codex/sessions/**/*.jsonl` |
  | `Claude` (`claude`) | Official `statusLine` hook -> `<repo>/data/claude.json` | Passive capture from Claude Code stdin; never calls unofficial OAuth endpoints or reads credentials |
- **3-Signal Aviation Pacing HUD (Fixed `USED %`)**:
  - `█` — **Current used %** (green within pace, yellow ahead of pace, red near cap)
  - `│` — **Target pace line** (where you should be right now to finish 100% by reset)
  - `▒◆` / `»` — **Projected end-of-window usage** at your current burn rate (conclusion-first `LOW ~68%` / `OK ~95%` / `FAST ~118%` / `CAP ~145%`, plus `Cap ETA`: `safe` / `in 18m` / `MAXED!`)
  - Early-window guard (`5h < 20m` or `7d < 6h` with `< 15%` used) shows `fresh` to prevent false spikes.
- **Pool Sustainability (`POOL(3)`) & `>> USE NEXT:` Coach**:
  - Computes combined 5h (`ok` / `≈cap` / `fast`) & 7d (`room` / `optimal` / `runway`) continuous-subscription sustainability across all 3 pools plus the earliest staggered `next reset:`.
  - Highlights expiring 5h surpluses and untouched/lagging 7d quotas while respecting 7d rationing vetoes.
- **4-Language i18n (`en`, `zh`, `ko`, `ja`)**:
  - Zero-dependency `i18n.py` + `locales/{en,zh,ko,ja}.json` with East Asian display-width alignment (`wcwidth`) and CJK/Korean/Japanese speech-bubble wrapping.
  - Switch live in TUI with **`[L]`** (persisted in `data/settings.json`) or launch with `--lang {auto,en,zh,ko,ja}`.
- **Unified Single-File SQLite Ledger & Interactive Charts (`<repo>/data/quotahud.db`)**:
  - All machine state (quota % snapshot history, deduplicated per-turn token events, instant-open snapshot, handoffs, hot memories) lives in one WAL-mode SQLite file inside `<repo>/data/` (gitignored, zero clutter in `~/`); backing everything up = copying one file.
  - Token events are read offline from local CLI session logs (never auto-cleaned, zero network calls). Legacy JSONL ledgers from pre-0.1.2 installs are imported once, idempotently, then left on disk as a frozen cold backup.
  - Press **`[S]`** in TUI for built-in 7-day token/model analytics, or run `python quotahud.py --report` to open a self-contained offline HTML SVG chart dashboard (`data/report.html`).
- **MCP Server for Multi-Agent Coordination (`--mcp`)**:
  - A pure-stdlib MCP stdio server mountable in Claude Code / Codex CLI / Gemini CLI: `claude mcp add --scope user quotahud -- python <repo>/quotahud.py --mcp`.
  - 9 tools: `quota_status` (snapshot-first with data age + server-side refresh throttle; Claude intentionally not exposed), `handoff_save` / `handoff_claim` (structured work handoffs between CLIs, stale-open auto-expiry per repo+branch; claims also return the repo's recent journal), `memory_save` / `memory_search` (shared FTS hot memories, 60-day TTL unless pinned), `activity_log` / `work_overview` (shared work journal + read-only cross-repo overview, see below), `notify` (Windows toast / `notify-send`, optional chime), `play_sound` (bundled chimes, never OS system sounds).
  - **Work journal** (`activities`, 30-day TTL): agents log one line per milestone/decision/blocker via `activity_log`, and a git post-commit hook records every commit deterministically — local-only, no vendor contact, never fails a commit. Recommended one-time setup: `python quotahud.py --install-git-hooks-global` points git's global `core.hooksPath` at a QuotaHUD-managed dir covering **every repo on the machine, present and future**, with delegate stubs that forward to each repo's own `.git/hooks/*` (blocking hooks keep their veto). Per-repo alternative: `--install-git-hook <repo>`. `work_overview` then answers "which projects moved recently, what's blocked, which repos exist" across all CLIs without consuming any handoff; set `"repos_roots": "<path>"` (string or list) in `data/settings.json` to also list repos the journal has never seen (scanned on demand, two levels deep).
  - Three alert severities shared by `notify` and `play_sound`: `info` = task finished / FYI, `warning` = the user must make a choice, `error` = failure needs a human. Each has its own bundled chime under `sounds/` (regenerate with `python tools/make_sounds.py`).
  - Chime volume is set in `data/settings.json` (no UI yet, edit the file; re-read on every play, so no server restart): `"sound_volume": 60` for all kinds, or per kind `"sound_volume": {"info": 60, "warning": 100, "error": 100}` (0–100, 0 = mute).
  - The server ships usage guidance via the MCP `initialize` `instructions` field, so any connected CLI (Claude Code / Codex / Gemini) learns the severity semantics without a per-client skill.
- **Instant-Open TUI + Borderless Draggable Window**:
  - Opens immediately from the last stored snapshot without querying CLIs until you press **`[R]`**.
  - On Windows (`86x54`), launches a fixed-size borderless Windows Terminal window you can drag from anywhere inside the client area, automatically remembering its last coordinates.
- **Living Multi-Track Pixel-Art Mascot Stage (`pixel-animator-v1`)**:
  - Powered by `animator.py` (`SpriteAtlas` + `LayeredAnimator`) loading standard 3-file Aseprite + `pixel-animator-v1` pose bundles (`idle/`, `tired/`, or single-bundle root) under `sprites/<agent>/`.
  - Automatic quota-driven pose switching (`Near Cap` -> `tired`, normal -> `idle`) with per-agent manual preview (`[P]` pose toggle), independent random tracks (`ears`/`eyes` for Gemini, `ornament`/`eyes`/`brooch` for Claude, `tired_motion` when tired), expression cycling (`[M]`), on-demand triggers (`[T]`), and character-aware `[R]` refresh reactions.
  - High-precision Windows-stable render loop (`time.perf_counter()` + `winmm.timeBeginPeriod(1)`), bounded `128`-entry LRU Sixel/Kitty/Halfblock cache keyed by pose + `rig.state_signature()`, flicker-free Sixel `P2=0` in-place overwrite, and crisp `NEAREST` integer multiples of the `96x128` grid (`192x256` / `288x384` / `384x512`).
  - See [`sprites/SPEC.md`](sprites/SPEC.md).

## Usage

```bash
# One-shot print (queries all 3 CLIs and updates local snapshot)
python quotahud.py

# Interactive TUI (instant open; [R] Refresh, [S] Stats, [L] Lang, [P] Pose, [M] Expr, [T] Trigger, [+/-] Size, [1-3] Girl, [Q] Quit)
python quotahud.py --tui --lang auto

# Sync local read-only token logs and open interactive HTML chart report
python quotahud.py --report

# Sync local token logs into the unified database only
python quotahud.py --sync-tokens

# Machine-readable JSON output (for Waybar / scripts)
python quotahud.py --json

# Run as an MCP stdio server (quota status, handoffs, hot memories, notifications)
python quotahud.py --mcp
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

This links `~/.local/bin/quotahud`, creates `~/.local/share/applications/quotahud.desktop`, and wires the official Claude Code `statusLine` hook. `launch-linux.sh` auto-detects `kitty`, `alacritty`, `foot`, `ghostty`, `wezterm`, `konsole`, `gnome-terminal`, and `xterm` with fixed `86x54` borderless flags.

For tiling WMs such as Hyprland:

```ini
windowrulev2 = float, title:^(QuotaHUD)$
windowrulev2 = size 720 960, title:^(QuotaHUD)$
```

## Tests

Run the `unittest` suite (Python 3.11+ and Pillow — the suite exercises the pixel stage, so Pillow is required to run the tests even though it is optional at runtime):

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
