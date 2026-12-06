# QuotaHUD Development Constitution

Every change to this project must honor the five articles below. They are not
aspirations; each one is stated as testable rules, and a change that violates
any rule needs an explicit, written exception from the project owner before it
merges. **Articles are ordered by precedence: when two conflict, the earlier
article wins.**

---

## Article I — Never Endanger an Account

QuotaHUD must be impossible to ban a user over. Three questions decide whether
a mechanism is acceptable; all three answers must be "no / no / yes":

> Does it send extra traffic to an AI vendor's backend? — **must be no.**
> Does it touch credentials? — **must be no.**
> Does it use only official, documented features? — **must be yes.**

1. **Official local interfaces only.** Quota and usage come from official CLI
   commands and files the CLIs already write locally. No undocumented
   endpoints, no scraping, no OAuth replay.
2. **No automated request patterns.** Vendor-facing probes are user-triggered
   or server-side throttled (one per 300 s). Nothing may ever loop against a
   vendor API. (vault invariant INV-01)
3. **Vendor-invisible by preference.** When a capability can be built on
   vendor-invisible mechanisms (git hooks, local file reads, SQLite), that
   path wins over any CLI-side or vendor-side integration.
4. **Respect ban-wave weather.** When a vendor ecosystem is in a
   ban-sensitive period, QuotaHUD installs nothing into that vendor's tooling
   — even mechanisms believed safe (standing example: nothing is installed
   into `agy`).
5. **MCP tool use is the product working as designed** and is the only
   vendor-visible surface this project adds. It must stay indistinguishable
   from ordinary tool calls: no bulk traffic, no credential access, no
   background invocation.

## Article II — Security

User data stays on the user's machine, under the user's control.

1. **Local-only by default.** Everything QuotaHUD stores (quota history, token
   ledger, handoffs, memories, work journal) lives in `data/` on the user's
   disk. There is no telemetry, no upload, no phone-home code path — not even
   an optional one.
2. **No secrets, ever.** No credentials, tokens, or API keys are read, stored,
   or passed through. QuotaHUD only consumes what official CLIs already write
   to local disk or print when invoked.
3. **The public repo carries zero machine-local information.** Paths, user
   names, and generated hook scripts that embed local paths must live under
   gitignored directories (`data/`, `.git/hooks/`). (vault invariant INV-04)
4. **Injection-safe boundaries.** Anything that crosses into a shell or
   another process (PowerShell toasts, git hooks) passes user-controlled text
   via environment variables or arguments — never string interpolation into
   scripts.
5. **Destructive actions are user-invoked only.** Nothing deletes user data
   automatically. Every deletion path (`--clean-legacy`, a future ledger
   reset) requires an explicit command and refuses when preconditions are not
   met.

## Article III — Storage

The database must stay small forever, without ever lying to the user.

1. **Store facts once; derive the rest.** Columns that can be computed from
   stored columns (ISO strings, date/hour buckets, sums) are derived on read,
   never persisted.
2. **Hot/cold tiering caps growth.** Raw per-event rows are kept for a
   user-configurable window (`ledger_keep_raw_days`, default 30, `0` = keep
   forever); older rows fold into hourly aggregates. The database size
   plateaus instead of growing linearly.
3. **Totals are sacred (the achievement clause).** Lifetime per-agent token
   totals and long-range curves must survive every compaction, migration, and
   cleanup, bit-for-bit. Rollups may drop per-event detail; they may never
   drop amounts. Wiping statistics is allowed only through a dedicated,
   explicitly confirmed user action.
4. **Every TTL is visible and configurable.** Retention windows (memories 60d,
   journal 30d, ledger raw rows 30d) are named constants documented to the
   user, not magic numbers.
5. **Schema changes prove themselves on real data.** Any migration runs on a
   copy of a real database first and must show identical counts and totals
   before it touches the original.

## Article IV — Performance

The HUD must feel instant; background cost must be zero.

1. **Instant open.** The TUI renders from the last stored snapshot without
   querying anything. Live probes happen only on explicit user action
   (`[R]`) or throttled, explicit MCP refreshes.
2. **Incremental, never full rescans.** Ingest reads only files whose mtime
   changed (cursor in `ingest_files`); queries hit indexes, not table scans.
3. **Event-driven, no loops.** There are no timers, schedulers, or background
   threads polling anything. Work happens when an event happens: a commit, a
   tool call, a keypress, an ingest.
4. **Bounded external work.** Anything that shells out (git scans, probes) has
   a per-call timeout and a total budget, and reports truncation instead of
   hanging.
5. **Standard library only.** No dependency may be added for convenience;
   Pillow stays optional and only for the mascot stage.

## Article V — Portability

Clone and run, on both platforms, with nothing to install.

1. **Windows and Linux (Arch) are both first-class.** Every feature ships with
   backends for both, or degrades gracefully on the one that lacks it
   (structured `{ok, backend, error}` results — never a crash, never a
   platform-specific import at module top level).
2. **Deployment is `git clone` + a system Python.** No virtualenv requirement,
   no build step, no installer beyond optional convenience scripts
   (`install-windows.ps1` / `install-linux.sh`), no admin rights.
3. **Everything lives relative to the repo.** State stays in `<repo>/data/`;
   nothing is scattered into `~/`, the registry, or system directories.
4. **The user's configuration is not ours to touch** (owner ruling,
   2026-12-06). When a feature seems to need a change outside the repo —
   global git config, shell profiles, another tool's settings — a repo-local
   or per-target alternative wins even when it is less convenient. A
   surviving exception must be user-invoked, disclose exactly what changes
   where, roll back with one command, and be self-diagnosable when stale.
   Standing consequence: QuotaHUD installs no git hooks at all — journal
   capture relies on agent guidance plus on-demand git scans; guidance
   snippets for the CLIs' global memory files are provided as templates the
   user pastes in themselves.
5. **Never trust platform defaults.** Subprocess and file I/O always pass an
   explicit encoding (host defaults like cp932/cp1252 corrupt silently);
   paths go through `pathlib`; scripts handed to `sh` use POSIX-style paths
   and `\n` line endings; timestamps account for platform quirks (e.g.
   Windows rejecting near-epoch local conversions).
6. **Portability is tested, not assumed.** Platform-conditional code paths get
   live-fire tests on the platform that exercises them, and tests must never
   depend on or mutate machine state outside their temp dirs (e.g. isolate
   git config via `GIT_CONFIG_GLOBAL`).

---

*Established 2026-12-06 by luvmagi; Article V (portability) added later the
same day. Amendments require the project owner's explicit decision, recorded
in the project-lead vault.*
