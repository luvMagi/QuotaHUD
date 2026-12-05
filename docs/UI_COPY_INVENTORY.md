# QuotaHUD UI Copy, States & Character Dialogue Inventory (i18n Reference)

Complete catalog of every user-facing UI element, label, badge, sub-tab, character state, dialogue line, and exported report string in **QuotaHUD**, structured to support copywriting refinement (more expressive AI girl personas) and 4-language **i18n (`en`, `zh`, `ko`, `ja`)**.

> **Window & Layout Constraints**
> - Default fixed TUI window: **`86 cols × 54 rows`** (upper HUD width: `84 cols`; lower stage: `32 rows`, split into left portrait `48 cols` + gap + right info panel `33–34 cols`).
> - **Important for `zh` / `ko` / `ja`**: CJK / Hangul / Kana characters occupy **2 terminal columns** each (`East Asian Width = W/F`), whereas naive padding/truncation (`len()`, `{s:<N}`, `s[:N]`) counts Unicode code points. The display-width helpers in `i18n.py` (built on `unicodedata.east_asian_width`) handle alignment, truncation and speech-bubble wrapping; respect the **Max Display Cols** budget listed in each table below when adding or retranslating copy.

> [!note] This document was the planning input for the i18n work, not its output
> It was written before `i18n.py` and `locales/` existed, so the "i18n Key (Suggested)" columns record what the keys were *proposed* to be. Some shipped differently — most visibly the fleet line, renamed to `POOL(N)` with a reworked state vocabulary.
>
> **`locales/en.json` is the source of truth for keys and English copy.** Use this inventory for layout budgets, screen structure and character-state intent; verify any key name against `locales/en.json` before relying on it.

---

## 1. Screen & Navigation Map

```text
QuotaHUD TUI (86 × 54)
├── Upper Panel: Live Quota HUD (always visible)
│   ├── Header & 3-Signal Legend
│   ├── Per-Provider 5h / 7d Rows (Gemini, Codex, Claude)
│   ├── Pool Sustainability Line (`POOL(N)`)
│   ├── Recommendation Coach (`>> USE NEXT:`)
│   └── Primary Action Bar / Transient Status Banner
└── Lower Panel: 32-Row Interactive Stage (switchable)
    ├── Mascot View (default; `[1] Gemini`, `[2] Codex`, `[3] Claude`, `[Tab]` next)
    │   ├── Left Canvas (48 × 32): Sixel / Kitty / Halfblock portrait OR Placeholder Card + Track Caption
    │   └── Right Panel (33 × 32): Tabs, Name + Pose Badge, Archetype, Mood Headline, Quota Detail, Speech Bubble, Telemetry & Hotkeys
    └── Stats View (`[S]` toggle)
        ├── All-Time Usage Ledger Table
        ├── Daily Non-Cache Burn (Last 7 Days)
        ├── Top Models (All-Time · Est. API USD)
        ├── Active Burn Rate (tok/min)
        └── Ledger Footer & View Controls
External Views
├── Offline HTML Analytics Report (`[E]` or `--report` -> `data/report.html`)
└── Claude Code `statusLine` Sidecar (`claude_statusline_hook.py`)
```

---

## 2. Upper Panel: Live Quota HUD

Source: `quotahud.py` (`render_report`, `_render_hud_bar`, `_format_status_col`, `_format_hit_col`, `_render_fleet_line`, `_pick_use_next`).

### 2.1 Header & Progress Bar Legend

| i18n Key (Suggested) | Current Text | Max Cols | Explanation / Context |
| --- | --- | --- | --- |
| `hud.title` | `QUOTAHUD` | 12 | App header title (top-left) |
| `hud.legend.now` | `█ now` | 8 | Legend: current used % |
| `hud.legend.pace` | `│ pace` | 9 | Legend: target pace marker for current elapsed time |
| `hud.legend.est` | `▒◆/» est` | 10 | Legend: projected end-of-window landing spot (`»` = >100%) |

### 2.2 Provider Quota Rows (5h / 7d)

Row format: ` {AGENT:<6} {WIN:<2} [{BAR:20}] {PCT:5.1f}% {STATUS:<13} {RESET:<6} {HIT:<10} ({META})`

| i18n Key (Suggested) | Current Text | Max Cols | Trigger / Meaning |
| --- | --- | --- | --- |
| `hud.win.5h` | `5h` | 2 | Rolling 5-hour window label |
| `hud.win.7d` | `7d` | 2 | Rolling 7-day weekly window label |
| `hud.status.unused` | `UNUSED!` | 13 | `used == 0%` or reset timer passed (nudge to start using) |
| `hud.status.early` | `early` | 13 | Early-window guard (`5h < 20m` or `7d < 6h` with `< 15%` used) |
| `hud.status.unknown` | `-` | 13 | No `resets_at` or unknown duration |
| `hud.status.cap` | `est {pct}% CAP!` | 13 | `used >= 85%` (near ceiling warning) |
| `hud.status.burn` | `est {pct}% USE!` | 13 | `pace < 0.75` (lagging behind pace — burn more to avoid waste) |
| `hud.status.pace` | `est {pct}% pace` | 13 | `0.75 <= pace <= 1.15` (on target pace) |
| `hud.status.fast` | `est {pct}% fast` | 13 | `pace > 1.15` (burning faster than linear pace) |
| `hud.reset.idle` | `idle` | 6 | No active reset timer |
| `hud.reset.now` | `now` | 6 | Reset countdown `<= 0` |
| `hud.hit.none` | `-` | 10 | `unused` / `early` / `unknown` |
| `hud.hit.no_hit` | `no hit` | 10 | Current pace will not hit 100% before reset |
| `hud.hit.hit_now` | `HIT!` | 10 | Already at `100%` used |
| `hud.hit.eta` | `hit {dur}` | 10 | Estimated time until hitting `100%` at current burn rate |
| `hud.source.live` | `live` | 14 | Live query from official CLI |
| `hud.source.cache` | `cache` | 14 | Loaded from `data/last_snapshot.json` at instant startup |
| `hud.source.hook` | `hook` | 14 | Captured passively via Claude `statusLine` hook |
| `hud.source.session` | `session cache` | 14 | Codex fallback from `~/.codex/sessions/**/*.jsonl` |
| `hud.source.waiting` | `waiting` | 14 | Waiting for first Claude hook update |
| `hud.source.unavailable` | `unavailable` | 14 | CLI binary not found on `PATH` |
| `hud.source.timeout` | `timeout` | 14 | CLI probe timed out |
| `hud.source.error` | `error` | 14 | CLI/parse error |
| `hud.age.now` | `now` | 4 | Cache age `< 60s` (otherwise `{n}m`, `{n}h`, `{n}d`) |

### 2.3 Provider Error & Waiting Messages (Inline Row, Max 70 Cols)

| i18n Key (Suggested) | Current Text | Source |
| --- | --- | --- |
| `err.agy.missing` | `agy CLI not found on PATH` | `fetch_agy` |
| `err.codex.missing` | `codex CLI not found on PATH` | `fetch_codex` |
| `err.timeout` | `timed out ({sec}s)` | `fetch_agy` |
| `err.codex.timeout` | `app-server timed out ({sec}s)` | `fetch_codex` |
| `err.agy.no_groups` | `no quota groups returned` | `fetch_agy` |
| `err.claude.no_cache` | `send 1 Claude Code message to populate official statusLine cache` | `fetch_claude` |
| `err.claude.no_rl` | `no rate_limits in cache yet (send 1 Claude message)` | `fetch_claude` |
| `err.claude.empty_rl` | `rate_limits empty in cache` | `fetch_claude` |
| `err.claude.read_fail` | `cache read failed: {err}` | `fetch_claude` |
| `hud.empty_snapshot` | `No cached quota yet — press [R] to query Gemini / Codex / Claude.` | `render_report` |

### 2.4 Pool Sustainability & Use-Next Coach

Shipped as `POOL(N)`; the `fleet.*` keys proposed in earlier drafts were never used.

| i18n Key | Current Text | Max Cols | Meaning |
| --- | --- | --- | --- |
| `pool.waiting` | `POOL: waiting for quota data` | 80 | No valid provider windows yet |
| `pool.label` | `POOL({n})` | 10 | Active provider pool count |
| `pool.5h.ok` | `{pct}% ok` | 12 | Combined 5h utilization `<= 85%` (sustainable) |
| `pool.5h.cap` | `{pct}% ≈cap` | 12 | Combined 5h utilization `85%..105%` |
| `pool.5h.fast` | `{pct}% fast` | 12 | Combined 5h utilization `> 105%` |
| `pool.7d.idle` | `  0% (idle)` | 20 | Combined 7d ratio `<= 0.01` |
| `pool.7d.room` | `{pct}% ({x}x room)` | 20 | Combined 7d ratio `<= 0.85` (sustainable + headroom multiplier) |
| `pool.7d.optimal` | `{pct}% (optimal)` | 20 | Combined 7d ratio `0.85..1.05` |
| `pool.7d.runway` | `{pct}% ({d}d runway)` | 20 | Combined 7d ratio `> 1.05` (projected days of capacity per week) |
| `pool.next_reset` | `next reset:` | 12 | Earliest staggered reset across pools |
| `pool.na` | `n/a` | 6 | No data for this window |
| `fleet.refill` | `refill: {agent} {dur}` | 24 | Earliest staggered 7d reset among active pools |
| `coach.prefix` | `>> USE NEXT:` | 14 | Recommendation prefix |
| `coach.all_cap` | `All active agents near cap — pause or wait for next reset` | 68 | All pools `5h >= 85%` or `7d >= 90%` |
| `coach.reason.7d_unused` | `7d 100% unused` | 26 | Untouched weekly quota |
| `coach.reason.7d_expiring` | `7d {left}% left, {dur}!` | 26 | `< 48h` left with `>= 25%` remaining |
| `coach.reason.7d_burn` | `7d est {est}%` | 26 | Weekly pace lagging (`burn`) |
| `coach.reason.5h_expiring` | `5h {left}% left, {dur}!` | 26 | `<= 2.5h` left with `>= 50%` remaining |
| `coach.reason.5h_burn` | `5h est {est}%` | 26 | 5h pace lagging (`burn`) |
| `coach.reason.5h_unused` | `5h unused` | 26 | Untouched 5h window |
| `coach.reason.7d_left` | `7d {left}% left` | 26 | Default remaining 7d quota summary |

### 2.5 Primary Action Bar & Transient Banner Notes

| i18n Key (Suggested) | Current Text | Context |
| --- | --- | --- |
| `bar.refresh` | `[R] Refresh` | Query all 3 CLIs + reload sprites + sync token logs |
| `bar.stats` | `[S] Stats` | Toggle lower stage between Mascot and Stats |
| `bar.charts` | `[E] Charts` | Export and open `data/report.html` |
| `bar.mode` | `[G] Mode` | Toggle Sixel/Kitty <-> Halfblock |
| `bar.drag` | `[Drag] Move` | Windows-only borderless drag hint |
| `bar.quit` | `[Q] Quit` | Exit TUI |
| `note.refreshing` | `Refreshing quotas & syncing local token logs...` | Shown during `[R]` |
| `note.syncing_stats` | `Syncing local read-only token logs...` | Shown when entering `[S]` |
| `note.generating_charts` | `Generating interactive HTML charts...` | Shown during `[E]` |
| `note.opened_charts` | `Opened charts: {filename}` | 2.5s banner after `[E]` |
| `note.expression` | `Expression: {track} -> {state}` | 2.0s banner after `[M]` |
| `note.no_state_track` | `No state track in {name} ({pose}) — use [P] or [T]` | 2.0s banner when `[M]` has no state track |
| `note.pose_locked` | `Pose: {pose} (locked)` | 2.0s banner after `[P]` locks a pose |
| `note.pose_auto` | `Pose: auto ({pose})` | 2.0s banner when `[P]` returns to auto |
| `note.pose_single` | `Only {pose} pose available for {name}` | 2.0s banner if agent only has 1 pose |

---

## 3. Lower Stage: Mascot Sub-Tabs (`[1] Gemini` / `[2] Codex` / `[3] Claude`)

Source: `sprite_stage.py` (`AGENT_META`, `_placeholder_portrait`, `render_stage_lines`) & `quotahud.py` (`_character_stage_context`).

### 3.1 Mascot Stage Chrome, Badges & Controls

| i18n Key (Suggested) | Current Text | Max Cols | Location |
| --- | --- | --- | --- |
| `stage.tab` | `[{idx}]{name}{dot}` | 11 | Top of right panel (`*` = rig loaded) |
| `stage.pose_badge` | `[{pose}·{mode}]` | 14 | Next to character name (`auto` / `lock`) |
| `stage.pose.idle` | `idle` | 6 | Pose name: normal / energetic |
| `stage.pose.tired` | `tired` | 6 | Pose name: fatigued / near cap |
| `stage.pose_mode.auto` | `auto` | 4 | Quota-driven automatic pose |
| `stage.pose_mode.lock` | `lock` | 4 | User-locked preview pose via `[P]` |
| `stage.detail` | `5h {u5}% ({r5}) · 7d {u7}% ({r7})` | 33 | Compact quota line below mood headline |
| `stage.caption.fallback` | `base:idle` | 48 | Portrait bottom caption fallback |
| `stage.placeholder.hint1` | `place pixel-animator-v1 bundle in:` | 46 | Placeholder card (when no rig loaded) |
| `stage.placeholder.hint2` | `sprites/{agent}/` | 46 | Placeholder card folder path |
| `stage.placeholder.hint3` | `sprites.png + sprites.json + animator.json` | 46 | Placeholder card required files |
| `stage.telemetry.gfx` | `{mode} {mult}x ({w}x{h}px)` | 33 | Active Sixel/Kitty backend + integer grid scale |
| `stage.telemetry.halfblock` | `halfblock ▀ ({w}x{h})` | 33 | Active Unicode halfblock fallback |
| `stage.telemetry.lru` | `lru: {len}/{max} · hits {hits}` | 33 | LRU cache stats |
| `stage.telemetry.render` | `render: {mode}` | 33 | Shown when no rig is loaded |
| `stage.telemetry.awaiting` | `rig: awaiting animator.json` | 33 | Shown when no rig is loaded |
| `stage.telemetry.err` | `err: {error[:27]}` | 33 | Shown when `animator.json` failed to load |
| `stage.keys.row1` | `[P] pose   [M] expr   [T] trigger` | 33 | Right-panel control row 1 |
| `stage.keys.row2` | `[G] mode  [+/-] size  [1-3 / Tab]` | 33 | Right-panel control row 2 |

---

## 4. AI Girls: Personas, Animation Capabilities, States & Dialogue

> This section is the **main copywriting workspace** for making each character feel distinct and alive across `en` / `zh` / `ko` / `ja`.
>
> **Speech Bubble Budget**: inner width **`29 cols`**, max **`5 lines`** (~`135` ASCII chars or ~`65` CJK chars).
> **Headline Budget**: max **`33 cols`** (~`16` CJK chars).

### 4.1 Character Profiles & Actual Animation Capabilities

| Agent Key | Current Display Name | Current Archetype (`33 cols`) | Loaded Poses | Available Tracks & Clips (Visual Assets) | `[R]` Refresh Reaction |
| --- | --- | --- | --- | --- | --- |
| `gemini` | `Gemini` | `Heterochromia Catgirl` | `idle`, `tired` | **`idle`**: `ears` (`ear_a_plus`, `ear_b1_lag`), `eyes` (`blink_soft`, `blink_happy`, `blink_classic`), `mouth` state (`idle`, `happy_fang`, `happy_open`, `soft_smile`)<br>**`tired`**: `tired_motion` (`zoned-out`, `side-glance`, `doze`) | `idle`: `mouth -> happy_fang` (3.5s) + `ears` flick<br>`tired`: `tired_motion` |
| `claude` | `Claude` | `Long-Hair Orange Girl` | `idle`, `tired` | **`idle`**: `ornament` (`sway_silk_10f`, `sway_fine_8f`), `eyes` (`blink_soft`, `blink_sleek`), `brooch` (`glint_sheen`, `glint_pulse`) *(aloof design: no happy mouth track)*<br>**`tired`**: `tired_motion` (`tired_blink`, `tired_sigh`, `tired_doze`, `tired_glance`, `sway_fine_8f`, `sway_silk_10f`) | `idle`: `brooch` glint + `ornament` sway<br>`tired`: `tired_motion` |
| `codex` | `Codex` | `Dragon-Horn Girl` | *(none yet)* | Placeholder card until `sprites/codex/` bundles are added | Fallback (`trigger_all_random`) |

### 4.2 Quota -> Mood -> Pose State Machine

Evaluated in priority order inside `quotahud.py:_character_stage_context()`:

| Priority | Mood ID | Trigger Condition | Auto Pose | Current Headline (`33 cols`) |
| --- | --- | --- | --- | --- |
| 1 | `standby` *(currently returns `"idle"`)* | No quota data or error with empty windows | `idle` | `Status: Standby` |
| 2 | `cap` | `5h >= 85%` OR `7d >= 90%` | **`tired`** *(if rig exists)* | `Mood: Near Cap!` |
| 3 | `use` | `5h` pace analysis state == `"burn"` (`pace < 0.75`) | `idle` | `Mood: Waiting for You (USE!)` |
| 4 | `fast` | `7d` state == `"fast"` OR `5h` state == `"fast"` (`pace > 1.15`) | `idle` | `Mood: Full Throttle!` |
| 5 | `idle` | Default (on pace, early window, or unused) | `idle` | `Mood: Smooth Cruise` |

> **Suggested Additional Moods for Richer Humanization** (optional expansion when rewriting):
> - `unused`: `7d == 0%` or `5h == 0%` (character has not been talked to yet — distinct from `idle`!)
> - `exhausted`: `5h >= 100%` or `7d >= 100%` (completely out of quota vs `cap` warning at 85–90%)
> - `early`: just reset (`early` window guard — refreshed / waking up!)
> - `pose_locked`: optional playful reaction line when the user manually locks `tired` or `idle` with `[P]`
> - Multiple lines per `(agent, mood)` bucket (rotated gently or picked per session) so the girls do not repeat the exact same sentence every day.

### 4.3 Current Speech Bubble Copy Matrix (Per Character × Mood)

| Mood | Gemini (Current) | Claude (Current) | Codex (Current) |
| --- | --- | --- | --- |
| `standby` | `Waiting for live quota data. Press [R] to refresh!` | `Waiting for live quota data. Press [R] to refresh!` | `Waiting for live quota data. Press [R] to refresh!` |
| `cap` (`tired`) | `Almost at the ceiling! Let me rest and switch to another girl for now.` | `Near the ceiling. I will rest here — switch to someone else for now.` | `Almost at the ceiling! Let me rest and switch to another girl for now.` |
| `use` | `5h still has {left5}% left and resets in {r5} — come use me!` | `5h still has {left5}% unused ({r5} left). Do not let it go to waste.` | `5h still has {left5}% left and resets in {r5} — come use me!` |
| `fast` | `We are burning nicely! Weekly subscription is getting full value.` | `Steady burn. We are getting full value from this week's quota.` | `We are burning nicely! Weekly subscription is getting full value.` |
| `idle` | `Right on target pace. Plenty of room to keep building together!` | `On pace and composed. Plenty of headroom whenever you are ready.` | `Right on target pace. Plenty of room to keep building together!` |

*Template variables currently available in `_character_stage_context`:*
- `{u5}` / `{left5}` — 5h used % / remaining %
- `{u7}` / `{left7}` — 7d used % / remaining %
- `{r5}` / `{r7}` — formatted time remaining until 5h / 7d reset (e.g. `1h03m`, `2d09h`, `idle`)

---

## 5. Lower Stage: Stats Sub-Tab (`[S]`)

Source: `quotahud.py:_render_stats_stage_lines` (`84 cols × 32 rows`).

| i18n Key (Suggested) | Current Text | Max Cols | Section / Notes |
| --- | --- | --- | --- |
| `stats.title` | `ALL-TIME USAGE LEDGER` | 26 | Header title |
| `stats.summary_paren` | `(7d {usd_7d} · today {usd_today})` | 36 | Header right summary |
| `stats.col.agent` | `AGENT` | 7 | Ledger table column 1 |
| `stats.col.share` | `SHARE` | 15 | Ledger table column 2 (`[████████░░] 80%`) |
| `stats.col.input` | `INPUT` | 8 | Ledger table column 3 (`input + cache_write`) |
| `stats.col.output` | `OUTPUT` | 8 | Ledger table column 4 |
| `stats.col.cache_rd` | `CACHE RD` | 9 | Ledger table column 5 |
| `stats.col.turns` | `TURNS` | 6 | Ledger table column 6 |
| `stats.col.usd` | `~API USD` | 10 | Ledger table column 7 |
| `stats.row.total` | `TOTAL` | 7 | Summary total row |
| `stats.sec.daily` | `DAILY NON-CACHE BURN (LAST 7 DAYS)` | 80 | Section 2 title (`G:`/`X:`/`C:` short tags on bars) |
| `stats.sec.top_models` | `TOP MODELS (ALL-TIME · EST. API USD)` | 80 | Section 3 title |
| `stats.model.in` | `in` | 3 | Inline prefix before model input count |
| `stats.model.out` | `out` | 4 | Inline prefix before model output count |
| `stats.empty.events` | `No token events synced yet — press [R] or [E] to ingest local CLI logs.` | 80 | Empty state for Top Models |
| `stats.sec.burn_rate` | `ACTIVE BURN RATE (NON-CACHE TOK/MIN BY MODEL · <=15M GAP)` | 80 | Section 4 title |
| `stats.rate.unit` | `/m` | 3 | Tokens per active minute suffix |
| `stats.empty.rate` | `Need >= 3 turns per model to compute active tok/min.` | 80 | Empty state for Burn Rate |
| `stats.footer.jsonl` | `permanent JSONL: data/token_events.jsonl ({n}t) · override rates: data/pricing.json` | 82 | Footnote line |
| `stats.keys.back` | `[S] Back to Mascot` | 24 | Footer hotkey 1 |
| `stats.keys.export` | `[E] Export HTML Charts` | 26 | Footer hotkey 2 |

---

## 6. Exported Offline HTML Analytics Report (`[E]` / `--report`)

Source: `history_store.py` (`generate_html_report`, `_svg_daily_stacked_bars`, `_svg_quota_lines`, `_svg_hourly_bars`).

| i18n Key (Suggested) | Current Text | Location |
| --- | --- | --- |
| `report.html_title` | `QuotaHUD Usage Analytics` | `<title>` |
| `report.h1` | `QuotaHUD · Permanent Usage Analytics` | `<h1>` |
| `report.subtitle` | `Generated {ts} · All-time Est. API Value: {all_usd} (7d: {usd_7d}) · All-time non-cache: {all_nc} (today: {today_nc}) · {turns} logged turns · {snaps} quota snapshots` | Header subtitle |
| `report.card.share` | `{share}% of est. $` | Agent card pill |
| `report.card.value_sub` | `all-time est. API value` | Agent card sub-label |
| `report.card.all_time` | `All-time In: {in} · Out: {out} · Cache: {cache}` | Agent card line 1 |
| `report.card.last_7d` | `Last 7d: {usd} ({nc}, {turns} turns)` | Agent card line 2 |
| `report.card.today` | `Today: {usd} ({nc}, {turns} turns)` | Agent card line 3 |
| `report.chart.daily.title` | `Daily Non-Cache Token Burn (Input + Cache Write + Output · Last 14 Days)` | Panel 1 heading |
| `report.chart.daily.tip` | `{day} · {agent}: {tokens} non-cache tokens` | Panel 1 SVG tooltip |
| `report.chart.quota.title` | `7-Day Quota % Trajectory (Permanent Snapshots)` | Panel 2 heading |
| `report.chart.quota.empty` | `Press [R] in QuotaHUD across your day to record 7d quota trajectory curves.` | Panel 2 empty state |
| `report.chart.quota.tip` | `{agent} · {iso} · 7d={u7}% 5h={u5}%` | Panel 2 SVG tooltip |
| `report.chart.hourly.title` | `24-Hour Burn Distribution (Last 7 Days · Local Time)` | Panel 3 heading |
| `report.chart.hourly.tip` | `{h}:00 - {h}:59 · {tokens} non-cache tokens (7d)` | Panel 3 SVG tooltip |
| `report.table.title` | `Top Models (All-Time Cumulative · Reference API Pricing)` | Panel 4 heading |
| `report.table.cols` | `Agent`, `Model`, `Turns`, `Active`, `Burn / min`, `Input (+CW)`, `Cache Read`, `Output`, `~Est. API USD` | Panel 4 headers |
| `report.table.empty` | `No token events recorded yet.` | Panel 4 empty state |

---

## 7. Sidecar & CLI Strings

| File | Current Text | Notes |
| --- | --- | --- |
| `claude_statusline_hook.py` | `{model} \| ctx {pct}% \| 5h {u5}% 7d {u7}%` (fallback: `Claude`) | Keep compact ASCII for Claude Code footer |
| `quotahud.py` (`main`) | CLI `--help` descriptions (`--tui`, `--graphics`, `--report`, `--no-open`, `--sync-tokens`, `--json`, `--timeout`) | Recommend adding `--lang {auto,en,zh,ko,ja}` + TUI `[L]` live language switch |
| `quotahud.py` (`--report`) | `Synced {n} new token events -> {path}` | CLI stdout feedback |

---

## 8. Recommended 4-Language i18n Blueprint (`en` / `zh` / `ko` / `ja`)

1. **Locale Bundles**: Store static JSON dictionaries under `locales/` (`en.json`, `zh.json`, `ko.json`, `ja.json`), zero external dependencies (Python `json` + `locale.getlocale()` auto-detect + `QUOTAHUD_LANG` env var + `--lang` CLI flag + `[L]` TUI hotkey persisted in `data/settings.json`).
2. **Display-Width-Safe Layout (`wcwidth`)**: Add a small stdlib helper using `unicodedata.east_asian_width(ch) in ("W", "F")` (width `2`, else `1`) to replace raw `len()`, `{s:<N}`, `{s:^N}`, `s[:N]`, and `_wrap_text()` (CJK/Japanese wrap by character rather than whitespace splitting!).
3. **Separate UI Chrome vs. Character Voice**: Keep system HUD labels (`hud.*`, `stats.*`, `report.*`) crisp and compact, while giving `characters.<agent>.<mood>` dedicated per-language persona files or sections so each AI girl's speech style (e.g., Gemini's affectionate catgirl tone, Claude's calm/aloof elegance, Codex's crisp dragon-horn energy) reads naturally in English, Chinese, Korean, and Japanese instead of literal translation.
4. **HTML Report `<html lang="...">`**: Inject the active locale code (`en` / `zh-CN` / `ko` / `ja`) and CJK-friendly font fallbacks in `history_store.py:generate_html_report()`.
