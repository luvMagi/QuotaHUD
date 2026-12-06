"""Unit tests for QuotaHUD (quota pacing, permanent ledger, pixel-animator-v1 stage & LRU cache)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import animator  # noqa: E402
import claude_statusline_hook  # noqa: E402
import history_store  # noqa: E402
import i18n  # noqa: E402
import pillow_support  # noqa: E402
import quotahud  # noqa: E402
import sprite_stage  # noqa: E402
import storage  # noqa: E402


class PaceAndFleetTests(unittest.TestCase):
    def test_early_window_guard_prevents_false_spike(self) -> None:
        now = 1_800_000_000.0
        # 5h window, only 10 minutes elapsed, 8% used -> must be "early", not "fast"
        win = quotahud.WindowQuota(
            label="5h",
            used_pct=8.0,
            resets_at=now + (5 * 3600 - 10 * 60),
            duration_seconds=quotahud.FIVE_HOURS_SECS,
        )
        analysis = quotahud._analyze_window(win, now)
        self.assertEqual(analysis.state, "early")
        self.assertIsNone(analysis.est_pct)

    def test_exact_projected_percentage_over_100(self) -> None:
        now = 1_800_000_000.0
        # 7d window, 60% elapsed (2.8 days left), 80% used -> est ~133%, state "fast"
        remaining = 7 * 86400 * 0.40
        win = quotahud.WindowQuota(
            label="7d",
            used_pct=80.0,
            resets_at=now + remaining,
            duration_seconds=quotahud.SEVEN_DAYS_SECS,
        )
        analysis = quotahud._analyze_window(win, now)
        self.assertEqual(analysis.state, "fast")
        self.assertIsNotNone(analysis.est_pct)
        self.assertAlmostEqual(analysis.est_pct, 133.33, places=1)
        badge = quotahud._format_status_col(analysis)
        self.assertIn("FAST ~133%", badge)
        self.assertNotIn(">100%", badge)
        # 60% of 7d elapsed (4.2d), 80% used -> remaining 20% takes 1.05d (25.2h = 1d01h)
        self.assertIsNotNone(analysis.hit_secs)
        self.assertAlmostEqual(analysis.hit_secs, 7 * 86400 * 0.60 * (20.0 / 80.0), delta=1.0)
        hit_col = quotahud._format_hit_col(win, analysis)
        self.assertIn("in 1d01h", hit_col)

    def test_expired_window_auto_zeros_without_0s_recommendation(self) -> None:
        now = 1_800_000_000.0
        expired_5h = quotahud.WindowQuota(
            label="5h",
            used_pct=47.0,
            resets_at=now - 5.0,
            duration_seconds=quotahud.FIVE_HOURS_SECS,
        )
        analysis = quotahud._analyze_window(expired_5h, now)
        self.assertEqual(analysis.state, "unused")
        self.assertIsNone(analysis.remaining_secs)
        self.assertEqual(quotahud._effective_used_pct(expired_5h, now), 0.0)

        items = [
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    expired_5h,
                    quotahud.WindowQuota("7d", 80.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
                updated_at=now - 3600,
            )
        ]
        pick = quotahud._pick_use_next(items, now)
        self.assertNotIn("0s!", pick)

    def test_lagging_window_encourages_use(self) -> None:
        now = 1_800_000_000.0
        # 5h window, 80% elapsed (1h left), only 20% used -> est 25%, state "burn" ("USE!")
        win = quotahud.WindowQuota(
            label="5h",
            used_pct=20.0,
            resets_at=now + 3600,
            duration_seconds=quotahud.FIVE_HOURS_SECS,
        )
        analysis = quotahud._analyze_window(win, now)
        self.assertEqual(analysis.state, "burn")
        badge = quotahud._format_status_col(analysis)
        self.assertIn("LOW  ~25%", badge)

    def test_fleet_sustainability_and_use_next(self) -> None:
        now = 1_800_000_000.0
        items = [
            quotahud.ProviderQuota(
                name="Gemini",
                windows=[
                    quotahud.WindowQuota("5h", 20.0, now + 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 30.0, now + 4 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
                updated_at=now,
            ),
            quotahud.ProviderQuota(
                name="Codex",
                windows=[
                    quotahud.WindowQuota("5h", 30.0, now + 3 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 25.0, now + 5 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
                updated_at=now,
            ),
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 15.0, now + 2 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 75.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
                updated_at=now,
            ),
        ]
        fleet = quotahud._render_fleet_line(items, now)
        self.assertIn("POOL(3)", fleet)
        self.assertIn("Claude", fleet)
        self.assertIn("next reset:", fleet)
        pick = quotahud._pick_use_next(items, now)
        self.assertIn("Gemini", pick)


class AnimatorAndStageTests(unittest.TestCase):
    def test_load_real_gemini_animator_advance_and_mouth_states(self) -> None:
        anim_path = ROOT / "sprites" / "gemini" / "animator.json"
        self.assertTrue(anim_path.is_file(), f"Missing Gemini animator bundle: {anim_path}")

        rig = animator.LayeredAnimator.load(anim_path, seed=42)
        self.assertEqual(rig.size, (384, 512))
        track_ids = [t.track_id for t in rig.tracks]
        self.assertEqual(track_ids, ["ears", "eyes", "mouth"])

        base_sig = rig.state_signature()
        base_img = rig.compose()
        self.assertEqual(base_img.size, (384, 512))

        # Advancing through random cooldowns must trigger independent visual transitions.
        changes = 0
        for _ in range(120):
            if rig.advance(50.0):
                changes += 1
        self.assertGreater(changes, 0)

        # Mouth state switching must update signature and pixels cleanly.
        self.assertTrue(rig.set_state("mouth", "happy_fang"))
        fang_sig = rig.state_signature()
        self.assertNotEqual(fang_sig, base_sig)
        fang_img = rig.compose()
        self.assertNotEqual(fang_img.tobytes(), base_img.tobytes())

        self.assertTrue(rig.set_state("mouth", "happy_open"))
        self.assertIn("mouth:happy_open", rig.status_summary())
        self.assertTrue(rig.set_state("mouth", "idle"))
        self.assertIn("mouth:idle", rig.status_summary())

        cycled = rig.cycle_state_tracks()
        self.assertIsNotNone(cycled)
        self.assertTrue(cycled.startswith("mouth -> "))

    def test_replace_blend_eliminates_ear_fold_ghosting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            # Base 16x16 image with an upright ear pixel at (2, 2)
            base_img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
            base_img.putpixel((2, 2), (200, 100, 255, 255))
            base_img.putpixel((8, 8), (240, 220, 210, 255))

            # Folded ear patch in region (0, 0, 8, 8): old (2, 2) is now transparent, new (2, 6) is opaque
            fold_patch = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
            fold_patch.putpixel((2, 6), (200, 100, 255, 255))

            animator.pack_aseprite_atlas(
                out_dir=out_dir,
                canvas_size=(16, 16),
                frames_in=[
                    animator.AtlasFrameInput(filename="base", image=base_img, duration_ms=100),
                    animator.AtlasFrameInput(
                        filename="ear_fold_01",
                        image=fold_patch,
                        duration_ms=80,
                        region=animator.Rect(0, 0, 8, 8),
                    ),
                ],
                frame_tags=[
                    {"name": "base", "from": 0, "to": 0, "direction": "forward"},
                    {"name": "ear_fold", "from": 1, "to": 1, "direction": "forward"},
                ],
                layers=[{"name": "base"}, {"name": "ears"}],
            )
            anim_cfg = {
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
                        "interval_ms": [2000, 3000],
                        "clips": [{"tag": "ear_fold", "weight": 1.0}],
                    }
                ],
            }
            anim_path = out_dir / "animator.json"
            anim_path.write_text(json.dumps(anim_cfg), encoding="utf-8")

            rig = animator.LayeredAnimator.load(anim_path, seed=1)
            self.assertEqual(rig.compose().getpixel((2, 2)), (200, 100, 255, 255))
            self.assertTrue(rig.trigger_track("ears", "ear_fold"))
            folded = rig.compose()
            # Vacated ear-tip pixel MUST be fully transparent (zero ghosting), while body & new ear stay intact.
            self.assertEqual(folded.getpixel((2, 2)), (0, 0, 0, 0))
            self.assertEqual(folded.getpixel((2, 6)), (200, 100, 255, 255))
            self.assertEqual(folded.getpixel((8, 8)), (240, 220, 210, 255))

    def test_lru_cache_hit_miss_eviction_and_sixel_p2_zero(self) -> None:
        cache = sprite_stage.GraphicFrameCache(maxsize=2)
        self.assertIsNone(cache.get(("k1",)))
        cache.put(("k1",), "v1")
        cache.put(("k2",), "v2")
        self.assertEqual(cache.get(("k1",)), "v1")  # k1 becomes MRU; k2 is now LRU
        cache.put(("k3",), "v3")  # evicts k2
        self.assertIsNone(cache.get(("k2",)))
        self.assertEqual(cache.get(("k1",)), "v1")
        self.assertEqual(cache.get(("k3",)), "v3")
        self.assertEqual(len(cache), 2)

        # Verify real Gemini character LRU cache + Sixel P2=0 overwrite header + Kitty + Halfblock.
        char = sprite_stage.load_agent_character("gemini", ROOT / "sprites", seed=7)
        self.assertTrue(char.has_rig)
        target = sprite_stage.resolve_target_size(sprite_stage.DEFAULT_SIZE_PRESET_INDEX)
        self.assertEqual(target, (384, 512))

        sixel1, hit1 = char.render_payload(graphics_mode="sixel", target_size=target)
        self.assertFalse(hit1)
        self.assertIsInstance(sixel1, str)
        assert isinstance(sixel1, str)
        self.assertTrue(sixel1.startswith('\x1bP0;0q"1;1;384;512'))
        self.assertIn("#0;2;5;5;5", sixel1)
        # Transparent margins & empty top bands must explicitly paint register #0 across full width (zero edge ghosting).
        self.assertIn("#0!384~-", sixel1)
        self.assertTrue(sixel1.endswith("\x1b\\"))

        # Second call with identical rig state MUST hit LRU cache.
        sixel2, hit2 = char.render_payload(graphics_mode="sixel", target_size=target)
        self.assertTrue(hit2)
        self.assertEqual(sixel2, sixel1)
        self.assertEqual(char.cache.hits, 1)

        # Changing mouth state misses once, then hits on repeat.
        self.assertTrue(char.set_state("mouth", "happy_fang"))
        sixel3, hit3 = char.render_payload(graphics_mode="sixel", target_size=target)
        self.assertFalse(hit3)
        self.assertNotEqual(sixel3, sixel1)
        _sixel4, hit4 = char.render_payload(graphics_mode="sixel", target_size=target)
        self.assertTrue(hit4)

        # Kitty & halfblock rendering also work cleanly.
        kitty, _khit = char.render_payload(graphics_mode="kitty", target_size=(192, 256))
        self.assertIsInstance(kitty, str)
        assert isinstance(kitty, str)
        self.assertTrue(kitty.startswith("\x1b_Ga=T,f=32,s=192,v=256,o=z,q=2,C=1,"))
        self.assertTrue(kitty.endswith("\x1b\\"))

        hb, _hhit = char.render_payload(graphics_mode="halfblock", target_size=target)
        self.assertIsInstance(hb, list)
        assert isinstance(hb, list)
        self.assertGreater(len(hb), 10)

    def test_stage_render_lines_and_placeholder(self) -> None:
        chars = sprite_stage.load_all_characters(ROOT / "sprites")
        res = sprite_stage.render_stage_lines(
            active_key="gemini",
            characters=chars,
            headline="Mood: Smooth Cruise",
            speech="Hello from pixel-animator-v1!",
            detail="5h 10% (4h) · 7d 20% (5d)",
            graphics_mode="sixel",
            size_preset_index=2,
        )
        self.assertEqual(len(res.lines), sprite_stage.STAGE_ROWS)
        self.assertIsNotNone(res.graphic_payload)
        self.assertIn("ears:", res.caption_line)
        self.assertIn("sixel 4x (384x512px)", "\n".join(res.right_lines))

        # Missing character falls back to clean pixel-animator-v1 placeholder card.
        res_missing = sprite_stage.render_stage_lines(
            active_key="codex",
            characters=chars,
            headline="Status: Standby",
            speech="Waiting",
            detail="idle",
            graphics_mode="sixel",
        )
        self.assertIsNone(res_missing.graphic_payload)
        self.assertIn("sprites/codex/", "\n".join(res_missing.lines))

        # Claude loads both idle and tired multi-track rigs (and ignores backup folder `bk/`).
        claude_char = chars["claude"]
        self.assertTrue(claude_char.has_rig)
        self.assertEqual(claude_char.available_poses, ("idle", "tired"))
        self.assertNotIn("bk", claude_char.rigs)
        self.assertEqual(claude_char.active_pose, "idle")
        self.assertEqual(claude_char.canvas_size, (384, 512))
        self.assertIn("ornament:", claude_char.status_summary())
        self.assertIn("eyes:", claude_char.status_summary())
        self.assertIn("brooch:", claude_char.status_summary())
        res_claude = sprite_stage.render_stage_lines(
            active_key="claude",
            characters=chars,
            headline="Mood: Smooth Cruise",
            speech="Ready!",
            detail="5h 10% · 7d 20%",
            graphics_mode="sixel",
            size_preset_index=2,
            pose_mode="auto",
        )
        self.assertIsNotNone(res_claude.graphic_payload)
        self.assertIn("ornament:", res_claude.caption_line)
        self.assertIn("[idle·auto]", "\n".join(res_claude.right_lines))

    def test_claude_and_gemini_multistate_poses_quota_sync_and_reactions(self) -> None:
        claude = sprite_stage.load_agent_character("claude", ROOT / "sprites", seed=11)
        gemini = sprite_stage.load_agent_character("gemini", ROOT / "sprites", seed=22)

        self.assertEqual(claude.available_poses, ("idle", "tired"))
        self.assertEqual(gemini.available_poses, ("idle", "tired"))
        assert claude.rig is not None
        self.assertEqual([t.track_id for t in claude.rig.tracks], ["ornament", "eyes", "brooch"])

        # Advancing Claude idle triggers independent ornament/eyes/brooch animations.
        idle_changes = 0
        for _ in range(260):
            if claude.advance(50.0):
                idle_changes += 1
        self.assertGreater(idle_changes, 0)

        # Render idle Sixel, switch to tired, ensure distinct signature & zero LRU cache collision.
        target = sprite_stage.resolve_target_size(sprite_stage.DEFAULT_SIZE_PRESET_INDEX)
        sixel_idle, hit_idle = claude.render_payload(graphics_mode="sixel", target_size=target)
        self.assertFalse(hit_idle)
        self.assertIsInstance(sixel_idle, str)
        idle_sig = claude.state_signature()

        self.assertTrue(claude.set_pose("tired"))
        assert claude.rig is not None
        self.assertEqual([t.track_id for t in claude.rig.tracks], ["tired_motion"])
        self.assertEqual(len(claude.rig.tracks[0].clips), 6)
        tired_sig = claude.state_signature()
        self.assertNotEqual(tired_sig, idle_sig)

        sixel_tired, hit_tired = claude.render_payload(graphics_mode="sixel", target_size=target)
        self.assertFalse(hit_tired)
        self.assertNotEqual(sixel_tired, sixel_idle)
        # Switching back to idle hits the warm LRU cache entry.
        self.assertTrue(claude.set_pose("idle"))
        sixel_idle_2, hit_idle_2 = claude.render_payload(graphics_mode="sixel", target_size=target)
        self.assertTrue(hit_idle_2)
        self.assertEqual(sixel_idle_2, sixel_idle)

        # Quota-driven auto-pose: Claude at 91% 7d (`cap`) automatically selects `tired`.
        now = time.time()
        cap_items = [
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 40.0, now + 7200, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 91.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
                updated_at=now,
            )
        ]
        chars = {"gemini": gemini, "codex": sprite_stage.LoadedCharacter("codex", "Codex", ""), "claude": claude}
        _txt, stg_cap, _row = quotahud.render_report(
            cap_items,
            interactive=True,
            characters=chars,
            active_agent="claude",
            graphics_mode="halfblock",
        )
        self.assertEqual(claude.active_pose, "tired")
        self.assertIsNotNone(stg_cap)
        assert stg_cap is not None
        self.assertIn("[tired·auto]", "\n".join(stg_cap.right_lines))

        # Manual override via `[P]` switches immediately to `idle` locked, then wraps back to `auto (tired)`.
        ov1, note1 = quotahud._cycle_pose_override(claude, "cap_7d", None)
        self.assertEqual(ov1, "idle")
        self.assertIn("idle", note1)
        _txt2, stg_lock, _row2 = quotahud.render_report(
            cap_items,
            interactive=True,
            characters=chars,
            active_agent="claude",
            graphics_mode="halfblock",
            pose_override=ov1,
        )
        self.assertEqual(claude.active_pose, "idle")
        assert stg_lock is not None
        self.assertIn("[idle·lock]", "\n".join(stg_lock.right_lines))
        self.assertIn("Status: Pose Locked", "\n".join(stg_lock.right_lines))

        ov2, note2 = quotahud._cycle_pose_override(claude, "cap_7d", ov1)
        self.assertIsNone(ov2)
        self.assertIn("auto (tired)", note2)

        # Character-aware refresh reactions: Gemini idle activates mouth revert; Claude idle/tired do not.
        gemini.set_pose("idle")
        self.assertTrue(gemini.trigger_refresh_reaction())
        self.assertIn("mouth:happy_fang", gemini.status_summary())

        claude.set_pose("idle")
        self.assertFalse(claude.trigger_refresh_reaction())
        self.assertIn("brooch:glint_", claude.status_summary())
        self.assertIn("ornament:sway_", claude.status_summary())

        claude.set_pose("tired")
        self.assertFalse(claude.trigger_refresh_reaction())
        self.assertIn("tired_motion:", claude.status_summary())
        self.assertNotIn("tired_motion:idle", claude.status_summary())

    def test_claude_statusline_hook_formatting(self) -> None:
        raw = {
            "model": {"display_name": "Sonnet"},
            "context_window": {"used_percentage": 24},
            "rate_limits": {
                "five_hour": {"used_percentage": 18.5, "resets_at": time.time() + 7200},
                "seven_day": {"used_percentage": 42.0, "resets_at": time.time() + 200000},
            },
        }
        line = claude_statusline_hook._format_status_line(raw, raw["rate_limits"])
        self.assertEqual(line, "Sonnet | ctx 24% | 5h 18% 7d 42%")


class MoodStateMachineTests(unittest.TestCase):
    def test_midweek_surplus_idle_5h_triggers_use_7d(self) -> None:
        # Case 1: Day 4, 7d only 20% used, 5h unused -> must be `use_7d` (not `idle` or `unused`).
        mood, pose = quotahud.resolve_mood(
            u5=0.0,
            u7=20.0,
            s5="unused",
            s7="burn",
            est7=35.0,
            rem7_hours=72.0,
            elapsed7_hours=96.0,
        )
        self.assertEqual((mood, pose), ("use_7d", "idle"))

    def test_midweek_surplus_with_active_5h_push_triggers_catchup(self) -> None:
        # Case 2: Day 4, 7d lagging at 20%, actively burning 5h (55%, fast) -> `catchup`.
        mood, pose = quotahud.resolve_mood(
            u5=55.0,
            u7=20.0,
            s5="fast",
            s7="burn",
            est7=35.0,
            rem7_hours=72.0,
            elapsed7_hours=96.0,
        )
        self.assertEqual((mood, pose), ("catchup", "idle"))

    def test_midweek_overburn_vetoes_use_5h_and_fast_with_ration(self) -> None:
        # Case 3: Day 4, 7d at 80% (est 140%, 72h left) + slow 5h -> `ration` vetoes `use_5h` and `fast`.
        mood, pose = quotahud.resolve_mood(
            u5=10.0,
            u7=80.0,
            s5="burn",
            s7="fast",
            est7=140.0,
            rem7_hours=72.0,
            elapsed7_hours=96.0,
        )
        self.assertEqual((mood, pose), ("ration", "idle"))

    def test_final_day_high_7d_triggers_finish_strong_not_ration(self) -> None:
        # Case 4: Day 7 final 12h at 82% (est 88%) -> `finish_strong` (not `ration`).
        mood, pose = quotahud.resolve_mood(
            u5=30.0,
            u7=82.0,
            s5="pace",
            s7="pace",
            est7=88.0,
            rem7_hours=12.0,
            elapsed7_hours=156.0,
        )
        self.assertEqual((mood, pose), ("finish_strong", "idle"))

    def test_day6_large_surplus_triggers_use_7d_urgent(self) -> None:
        # Case 5: Day 6 with 36h left and 40% unused (u7=60%) -> `use_7d_urgent`.
        mood, pose = quotahud.resolve_mood(
            u5=20.0,
            u7=60.0,
            s5="pace",
            s7="pace",
            est7=76.0,
            rem7_hours=36.0,
            elapsed7_hours=132.0,
        )
        self.assertEqual((mood, pose), ("use_7d_urgent", "idle"))

    def test_exhausted_5h_and_exhausted_7d_tiers(self) -> None:
        # Case 6: 5h at 100% with low 7d -> `exhausted_5h`; 7d at 100% -> `exhausted_7d`.
        self.assertEqual(
            quotahud.resolve_mood(u5=100.0, u7=30.0, s5="cap", s7="pace"),
            ("exhausted_5h", "tired"),
        )
        self.assertEqual(
            quotahud.resolve_mood(u5=40.0, u7=100.0, s5="pace", s7="cap"),
            ("exhausted_7d", "tired"),
        )

    def test_fleet_all_cap_requires_at_least_two_active_providers(self) -> None:
        # Case 7: All 3 providers near cap -> `all_cap`; single active provider near cap -> `cap_7d`.
        now = 1_800_000_000.0
        all_capped_items = [
            quotahud.ProviderQuota(
                name="Gemini",
                windows=[
                    quotahud.WindowQuota("5h", 90.0, now + 1800, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 60.0, now + 3 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
            ),
            quotahud.ProviderQuota(
                name="Codex",
                windows=[
                    quotahud.WindowQuota("5h", 40.0, now + 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 92.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
            ),
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 86.0, now + 2400, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 95.0, now + 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
            ),
        ]
        fleet_all = quotahud.summarize_fleet(all_capped_items, now)
        self.assertTrue(fleet_all.all_cap)
        self.assertIn("Claude", fleet_all.refill_text)
        mood_all, _h, speech_all, _d = quotahud._character_stage_context("gemini", all_capped_items, now, fleet=fleet_all)
        self.assertEqual(mood_all, "all_cap")
        self.assertIn("Claude", speech_all)

        # Single active provider at cap (others errored) -> must NOT trigger `all_cap`.
        single_active_items = [
            quotahud.ProviderQuota(name="Gemini", windows=[], source="error", error="agy missing"),
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 30.0, now + 7200, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 92.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
            ),
        ]
        fleet_one = quotahud.summarize_fleet(single_active_items, now)
        self.assertFalse(fleet_one.all_cap)
        mood_one, _, _, _ = quotahud._character_stage_context("claude", single_active_items, now, fleet=fleet_one)
        self.assertEqual(mood_one, "cap_7d")
        mood_err, _, _, _ = quotahud._character_stage_context("gemini", single_active_items, now, fleet=fleet_one)
        self.assertEqual(mood_err, "error")
        mood_standby, _, _, _ = quotahud._character_stage_context("codex", single_active_items, now, fleet=fleet_one)
        self.assertEqual(mood_standby, "standby")

    def test_single_window_provider_null_safety(self) -> None:
        # Case 8: Providers with only 5h (`u7=None`) or only 7d (`u5=None`) never crash.
        self.assertEqual(
            quotahud.resolve_mood(u5=20.0, u7=None, s5="burn", s7=None),
            ("use_5h", "idle"),
        )
        self.assertEqual(
            quotahud.resolve_mood(u5=None, u7=0.0, s5=None, s7="unused"),
            ("unused", "idle"),
        )
        self.assertEqual(
            quotahud.resolve_mood(u5=None, u7=92.0, s5=None, s7="cap"),
            ("cap_7d", "tired"),
        )
        now = 1_800_000_000.0
        only_5h = [
            quotahud.ProviderQuota(
                name="Codex",
                windows=[quotahud.WindowQuota("5h", 20.0, now + 3600, quotahud.FIVE_HOURS_SECS)],
                source="live",
            )
        ]
        mood, _head, speech, detail = quotahud._character_stage_context("codex", only_5h, now)
        self.assertEqual(mood, "use_5h")
        self.assertIn("7d n/a", detail)
        self.assertNotIn("{", speech)

    def test_pose_lock_override_and_unlock_recovery(self) -> None:
        # Case 9: `[P]` lock returns `pose_locked_tired` / `pose_locked_idle`, unlocking restores auto state.
        self.assertEqual(
            quotahud.resolve_mood(u5=10.0, u7=20.0, pose_mode="lock", locked_pose="tired"),
            ("pose_locked_tired", "tired"),
        )
        self.assertEqual(
            quotahud.resolve_mood(u5=95.0, u7=95.0, pose_mode="lock", locked_pose="idle"),
            ("pose_locked_idle", "idle"),
        )
        self.assertEqual(
            quotahud.resolve_mood(u5=95.0, u7=95.0, pose_mode="auto"),
            ("cap_7d", "tired"),
        )

    def test_pick_use_next_deprioritizes_ration_provider(self) -> None:
        now = 1_800_000_000.0
        # Claude is in `ration` (Day 4: 80% used, 72h left, est ~140%), Gemini is healthy (30% used).
        items = [
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 5.0, now + 1800, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 80.0, now + 72 * 3600, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
            ),
            quotahud.ProviderQuota(
                name="Gemini",
                windows=[
                    quotahud.WindowQuota("5h", 25.0, now + 3 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 30.0, now + 72 * 3600, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
            ),
        ]
        pick = quotahud._pick_use_next(items, now)
        self.assertIn("Gemini", pick)
        self.assertNotIn("Claude", pick)

    def test_dialogue_rotator_stable_across_frames_and_rotates_on_change_or_refresh(self) -> None:
        rotator = quotahud.DialogueRotator()
        lines = ["line A", "line B", "line C"]

        # Repeated animation ticks & tab switches keep the exact same line (zero flicker).
        first = rotator.select("gemini", "idle", lines)
        self.assertEqual(first, "line A")
        self.assertEqual(rotator.select("gemini", "idle", lines), "line A")
        self.assertEqual(rotator.select("claude", "idle", lines), "line A")
        self.assertEqual(rotator.select("gemini", "idle", lines), "line A")

        # Explicit `[R]` refresh rotates once, then remains stable.
        rotator.request_rotate("gemini")
        second = rotator.select("gemini", "idle", lines)
        self.assertEqual(second, "line B")
        self.assertEqual(rotator.select("gemini", "idle", lines), "line B")

        # Mood transition rotates cleanly and advances next cursor when returning.
        self.assertEqual(rotator.select("gemini", "ration", ["ration 1", "ration 2"]), "ration 1")
        third = rotator.select("gemini", "idle", lines)
        self.assertEqual(third, "line C")

        # Safe formatting never raises KeyError on missing variables.
        safe = "Hello {known} / {missing}".format_map(quotahud._SafeFormatDict({"known": "world"}))
        self.assertEqual(safe, "Hello world / -")


class I18nAndLayoutTests(unittest.TestCase):
    def test_all_four_locales_have_complete_ui_and_character_mood_parity(self) -> None:
        en_loc = i18n.load_locale("en")
        en_ui_keys = set(en_loc["ui"].keys())
        en_moods = {ag: set(en_loc[ag]["moods"].keys()) for ag in ("gemini", "claude", "codex")}

        for code in i18n.SUPPORTED_LANGS:
            loc = i18n.load_locale(code)
            self.assertEqual(set(loc["ui"].keys()), en_ui_keys, f"{code} UI key mismatch")
            for ag in ("gemini", "claude", "codex"):
                self.assertEqual(set(loc[ag]["moods"].keys()), en_moods[ag], f"{code}.{ag} mood mismatch")
                self.assertEqual(len(loc[ag]["moods"]), 19)

    def test_cjk_display_width_wrapping_and_speech_bubble_alignment(self) -> None:
        now = time.time()
        items = [
            quotahud.ProviderQuota(
                name="Gemini",
                windows=[
                    quotahud.WindowQuota("5h", 35.0, now + 3 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 80.0, now + 72 * 3600, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
                updated_at=now,
            ),
            quotahud.ProviderQuota(
                name="Claude",
                windows=[
                    quotahud.WindowQuota("5h", 20.0, now + 4 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 92.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
                updated_at=now,
            ),
        ]
        chars = sprite_stage.load_all_characters(ROOT / "sprites")
        for code in i18n.SUPPORTED_LANGS:
            rendered, stg, _row = quotahud.render_report(
                items,
                interactive=True,
                characters=chars,
                active_agent="gemini",
                graphics_mode="halfblock",
                lang=code,
            )
            assert stg is not None
            # Verify speech bubble borders align to exact 33 terminal columns in every language.
            bubble_rows = [r for r in stg.right_lines if "│" in i18n.strip_ansi(r)]
            self.assertGreater(len(bubble_rows), 0)
            for row in bubble_rows:
                self.assertEqual(i18n.display_width(row), 33, f"Misaligned bubble in {code}: {row!r}")
            # Verify HUD column header is rendered and no raw placeholder braces leak out.
            self.assertIn(i18n.t("hud.col.cap_eta", code), rendered)
            self.assertNotIn("{u7}", rendered)
            self.assertNotIn("{left7}", rendered)

    def test_language_cycle_persistence_and_localized_html_report(self) -> None:
        self.assertEqual(i18n.next_language("en"), "zh")
        self.assertEqual(i18n.next_language("zh"), "ko")
        self.assertEqual(i18n.next_language("ko"), "ja")
        self.assertEqual(i18n.next_language("ja"), "en")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data_dir = Path(tmp)
            i18n.save_lang(data_dir, "ja")
            self.assertEqual(i18n.load_saved_lang(data_dir), "ja")
            self.assertEqual(i18n.resolve_language("auto", data_dir=data_dir), "ja")
            self.assertEqual(i18n.resolve_language("ko", data_dir=data_dir), "ko")

            report_zh = history_store.generate_html_report(data_dir, lang="zh")
            text_zh = report_zh.read_text(encoding="utf-8")
            self.assertIn('<html lang="zh-CN">', text_zh)
            self.assertIn("永久用量分析面板", text_zh)

            report_ko = history_store.generate_html_report(data_dir, lang="ko")
            text_ko = report_ko.read_text(encoding="utf-8")
            self.assertIn('<html lang="ko">', text_ko)
            self.assertIn("영구 사용량 분석", text_ko)
            storage.close_storage(data_dir)  # release the DB file for tmp cleanup on Windows


class HistoryLedgerTests(unittest.TestCase):
    def test_sync_deduplicates_all_three_providers_and_generates_html_report(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            claude_dir = root / "claude"
            codex_dir = root / "codex"
            agy_dir = root / "agy"

            # 1. Claude: two streaming rows sharing the same message.id -> count only final row once
            claude_dir.mkdir()
            (claude_dir / "s1.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({
                            "timestamp": "2026-12-05T01:00:00Z",
                            "message": {
                                "id": "msg_1",
                                "model": "claude-opus-5",
                                "usage": {"input_tokens": 100, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200, "output_tokens": 20},
                            },
                        }),
                        json.dumps({
                            "timestamp": "2026-12-05T01:00:02Z",
                            "message": {
                                "id": "msg_1",
                                "model": "claude-opus-5",
                                "usage": {"input_tokens": 100, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200, "output_tokens": 450},
                            },
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 2. Codex: duplicate cumulative token_count event -> count once, split cached vs uncached input
            codex_dir.mkdir()
            codex_ev = {
                "timestamp": "2026-12-05T02:00:00Z",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 10000, "output_tokens": 500, "total_tokens": 10500},
                        "last_token_usage": {"input_tokens": 10000, "cached_input_tokens": 9000, "output_tokens": 500, "total_tokens": 10500},
                    },
                },
            }
            (codex_dir / "rollout.jsonl").write_text(
                json.dumps(codex_ev) + "\n" + json.dumps(codex_ev) + "\n",
                encoding="utf-8",
            )

            # 3. Gemini (agy): keep Gemini turn, skip 3P Claude turn inside AGY
            t_dir = agy_dir / "conv-1" / ".system_generated" / "logs"
            t_dir.mkdir(parents=True)
            (t_dir / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-05T03:00:00Z",
                            "model": "gemini-4-neon",
                            "input_tokens": 2000,
                            "cache_read_tokens": 8000,
                            "output_tokens": 600,
                        }),
                        json.dumps({
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-05T03:05:00Z",
                            "model": "claude-opus-5-5",
                            "input_tokens": 9999,
                            "cache_read_tokens": 0,
                            "output_tokens": 999,
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            first = history_store.sync_token_history(
                data_dir, claude_dir=claude_dir, codex_dir=codex_dir, agy_brain_dir=agy_dir
            )
            self.assertEqual(first, {"Gemini": 1, "Codex": 1, "Claude": 1})

            # Second sync must be 100% idempotent (zero duplicates)
            second = history_store.sync_token_history(
                data_dir, claude_dir=claude_dir, codex_dir=codex_dir, agy_brain_dir=agy_dir
            )
            self.assertEqual(second, {"Gemini": 0, "Codex": 0, "Claude": 0})

            events = storage.get_storage(data_dir).load_token_events()
            self.assertEqual(len(events), 3)
            by_ag = {e["agent"]: e for e in events}
            self.assertEqual(by_ag["Claude"]["output_tokens"], 450)
            self.assertEqual(by_ag["Codex"]["input_tokens"], 1000)
            self.assertEqual(by_ag["Codex"]["cache_read_tokens"], 9000)
            self.assertEqual(by_ag["Gemini"]["output_tokens"], 600)

            report = history_store.generate_html_report(data_dir)
            self.assertTrue(report.is_file())
            html_text = report.read_text(encoding="utf-8")
            self.assertIn("QuotaHUD · Permanent Usage Analytics", html_text)
            self.assertIn("gemini-4-neon", html_text)
            self.assertIn("claude-opus-5", html_text)
            self.assertIn("~$", html_text)

            summary = history_store.summarize_history(data_dir)
            self.assertGreater(summary["all_by_agent"]["Claude"]["est_usd"], 0.0)
            self.assertGreater(summary["all_by_agent"]["Codex"]["est_usd"], 0.0)
            self.assertGreater(summary["all_by_agent"]["Gemini"]["est_usd"], 0.0)
            storage.close_storage(data_dir)  # release the DB file for tmp cleanup on Windows

    def test_active_minutes_excludes_long_idle_gaps(self) -> None:
        # Burst 1: 3 turns over 2 minutes; 3-hour sleep gap; Burst 2: 2 turns over 1 minute
        base = 1_800_000_000.0
        timestamps = [base, base + 60, base + 120, base + 3 * 3600, base + 3 * 3600 + 60]
        mins = history_store.compute_active_minutes(timestamps)
        # 30s initial + 120s burst1 + 30s burst2 credit + 60s burst2 = 240s = 4.0 minutes
        self.assertAlmostEqual(mins, 4.0, places=2)


class PillowOptionalTests(unittest.TestCase):
    """Pillow is an optional runtime dependency; the stage degrades without it."""

    def test_require_pillow_raises_with_actionable_message(self) -> None:
        with mock.patch.object(pillow_support, "Image", None):
            with self.assertRaises(pillow_support.PillowUnavailableError) as ctx:
                pillow_support.require_pillow()
        self.assertIn(pillow_support.PILLOW_INSTALL_COMMAND, str(ctx.exception))

    def test_loader_degrades_to_placeholder_without_pillow(self) -> None:
        with mock.patch.object(sprite_stage, "PILLOW_AVAILABLE", False):
            char = sprite_stage.load_agent_character("claude", ROOT / "sprites")
            self.assertFalse(char.has_rig)
            self.assertEqual(char.error, pillow_support.PILLOW_MISSING_REASON)

            res = sprite_stage.render_stage_lines(
                active_key="claude",
                characters={"claude": char},
                headline="Status: Standby",
                speech="Waiting",
                detail="idle",
                graphics_mode="sixel",
            )

        self.assertEqual(len(res.lines), sprite_stage.STAGE_ROWS)
        self.assertIsNone(res.graphic_payload)
        card = "\n".join(res.lines)
        self.assertIn(pillow_support.PILLOW_INSTALL_COMMAND, card)
        # The Pillow hint replaces the bundle hint rather than stacking with it.
        self.assertNotIn("sprites/claude/", card)

    def test_missing_bundle_card_still_points_at_sprites_dir(self) -> None:
        # With Pillow present, an empty bundle slot keeps the original authoring hint.
        card = "\n".join(sprite_stage._placeholder_portrait("codex"))
        self.assertIn("sprites/codex/", card)
        self.assertNotIn(pillow_support.PILLOW_INSTALL_COMMAND, card)

    def test_pillow_hint_keys_exist_in_every_locale(self) -> None:
        for lang in ("en", "zh", "ko", "ja"):
            for key in ("stage.placeholder.no_pillow", "stage.placeholder.no_pillow_hint"):
                value = i18n.t(key, lang)
                self.assertFalse(value.startswith("stage.placeholder."), f"{lang}/{key} missing")


if __name__ == "__main__":
    unittest.main()
