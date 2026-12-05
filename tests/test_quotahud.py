"""Zero-dependency standard-library unit tests for QuotaHUD."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
import zlib

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import claude_statusline_hook  # noqa: E402
import quotahud  # noqa: E402
import sprite_stage  # noqa: E402


def _make_png(width: int, height: int, rgba_rows: list[list[tuple[int, int, int, int]]]) -> bytes:
    """Create a minimal valid 8-bit RGBA PNG byte string using stdlib zlib/struct."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I4s", len(data), tag) + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = bytearray()
    for row in rgba_rows:
        raw.append(0)  # filter type None
        for r, g, b, a in row:
            raw.extend((r, g, b, a))
    compressed = zlib.compress(bytes(raw))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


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
        self.assertIn("est 133%", badge)
        self.assertNotIn(">100%", badge)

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
        self.assertIn("USE!", badge)

    def test_fleet_sustainability_and_use_next(self) -> None:
        now = 1_800_000_000.0
        items = [
            quotahud.ProviderQuota(
                name="AGY Gemini",
                windows=[
                    quotahud.WindowQuota("5h", 20.0, now + 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 30.0, now + 4 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
                updated_at=now,
            ),
            quotahud.ProviderQuota(
                name="CODEX",
                windows=[
                    quotahud.WindowQuota("5h", 30.0, now + 3 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 25.0, now + 5 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="live",
                updated_at=now,
            ),
            quotahud.ProviderQuota(
                name="CLAUDE",
                windows=[
                    quotahud.WindowQuota("5h", 15.0, now + 2 * 3600, quotahud.FIVE_HOURS_SECS),
                    quotahud.WindowQuota("7d", 75.0, now + 2 * 86400, quotahud.SEVEN_DAYS_SECS),
                ],
                source="hook",
                updated_at=now,
            ),
        ]
        fleet = quotahud._render_fleet_line(items, now)
        self.assertIn("FLEET(3)", fleet)
        self.assertIn("CLAUDE", fleet)
        pick = quotahud._pick_use_next(items, now)
        self.assertIn("AGY Gemini", pick)


class SpriteAndHookTests(unittest.TestCase):
    def test_stdlib_png_decode_and_native_48x64_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "portrait.png"
            rows = [[(56, 189, 248, 255) if (x + y) % 2 == 0 else (0, 0, 0, 0) for x in range(48)] for y in range(64)]
            png_path.write_bytes(_make_png(48, 64, rows))

            w, h, decoded = sprite_stage.decode_png_rgba(png_path)
            self.assertEqual((w, h), (48, 64))
            self.assertEqual(decoded[0][0], (56, 189, 248, 255))
            self.assertEqual(decoded[0][1], (0, 0, 0, 0))

            rendered = sprite_stage.render_rgba_to_halfblocks(decoded)
            self.assertEqual(len(rendered), 32)

    def test_small_sprite_uses_fullblock_mosaic_mode(self) -> None:
        rows = [[(244, 114, 182, 255) for _ in range(24)] for _ in range(24)]
        rendered = sprite_stage.render_rgba_to_halfblocks(rows)
        self.assertEqual(len(rendered), 24)
        self.assertIn("██", rendered[0])

    def test_sixel_and_kitty_encoders_produce_valid_sequences(self) -> None:
        rows = [[(56, 189, 248, 255) if (x + y) % 2 == 0 else (0, 0, 0, 0) for x in range(12)] for y in range(16)]
        sixel = sprite_stage.encode_rgba_to_sixel(rows, scale=3)
        self.assertTrue(sixel.startswith('\x1bP0;1q"1;1;36;48'))
        self.assertTrue(sixel.endswith("\x1b\\"))
        self.assertIn("#0;2;", sixel)

        kitty = sprite_stage.encode_rgba_to_kitty(rows, scale=2)
        self.assertTrue(kitty.startswith("\x1b_Ga=T,f=32,s=24,v=32,o=z,q=2,C=1,"))
        self.assertTrue(kitty.endswith("\x1b\\"))

    def test_sprite_frame_names_and_2s_default_poll_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gem = root / "gemini"
            gem.mkdir()
            rows = [[(240, 240, 240, 255) for _ in range(16)] for _ in range(20)]
            (gem / "a_first.png").write_bytes(_make_png(16, 20, rows))
            (gem / "b_second.png").write_bytes(_make_png(16, 20, rows))

            sprites = sprite_stage.load_all_sprites(root)
            sp = sprites["gemini"]
            self.assertAlmostEqual(sp.fps, 0.5)  # 2s default poll cadence
            self.assertEqual(sp.frame_info("idle", 0), ("a_first.png", 16, 20, 1, 2))
            self.assertEqual(sp.frame_info("idle", 1), ("b_second.png", 16, 20, 2, 2))

            lines, _payload = sprite_stage.render_stage_lines(
                active_key="gemini",
                sprites=sprites,
                frame_index=1,
                mood="idle",
                headline="Test",
                speech="Hello",
                detail="detail",
                graphics_mode="sixel",
            )
            self.assertIn("b_second.png (16x20 · 2/2)", lines[-1])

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


if __name__ == "__main__":
    unittest.main()
