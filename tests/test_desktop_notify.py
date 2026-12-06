"""Unit tests for the bundled attention chimes, their generator, and volume settings."""
from __future__ import annotations

import array
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import wave

ROOT = Path(__file__).resolve().parent.parent
for entry in (ROOT, ROOT / "tools"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import desktop_notify  # noqa: E402
import make_sounds  # noqa: E402


class BundledChimeTests(unittest.TestCase):
    def test_every_kind_has_a_valid_bundled_wav(self) -> None:
        for kind in desktop_notify.SOUND_KINDS:
            wav_path = desktop_notify._bundled_wav(kind)
            self.assertTrue(wav_path.is_file(), f"missing chime: {wav_path}")
            with wave.open(str(wav_path), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getframerate(), make_sounds.SAMPLE_RATE)
                duration = wav.getnframes() / wav.getframerate()
                self.assertGreater(duration, 0.2, kind)
                self.assertLess(duration, 2.0, kind)

    def test_committed_wavs_match_the_generator(self) -> None:
        """The synth is deterministic; a drifted recipe must fail here, not on a user's ear."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for generated in make_sounds.build_all(Path(tmp)):
                committed = desktop_notify._bundled_wav(generated.stem)
                self.assertEqual(
                    generated.read_bytes(), committed.read_bytes(),
                    f"{committed} is stale; rerun `python tools/make_sounds.py`",
                )

    def test_recipes_cover_exactly_the_sound_kinds(self) -> None:
        self.assertEqual(set(make_sounds.RECIPES), set(desktop_notify.SOUND_KINDS))


class VolumeTests(unittest.TestCase):
    def _write_settings(self, data_dir: str, payload: object) -> None:
        (Path(data_dir) / "settings.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_load_sound_volume_accepts_number_and_per_kind_object(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            load = desktop_notify.load_sound_volume
            self.assertEqual(load(tmp, "info"), 100)  # no settings file yet

            self._write_settings(tmp, {"sound_volume": 60})
            self.assertEqual(load(tmp, "info"), 60)
            self.assertEqual(load(tmp, "error"), 60)

            self._write_settings(tmp, {"sound_volume": {"warning": 30}})
            self.assertEqual(load(tmp, "warning"), 30)
            self.assertEqual(load(tmp, "info"), 100)  # unlisted kind -> default

    def test_load_sound_volume_clamps_and_survives_garbage(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            load = desktop_notify.load_sound_volume
            self._write_settings(tmp, {"sound_volume": 250})
            self.assertEqual(load(tmp, "info"), 100)
            self._write_settings(tmp, {"sound_volume": -5})
            self.assertEqual(load(tmp, "info"), 0)
            self._write_settings(tmp, {"sound_volume": "loud"})
            self.assertEqual(load(tmp, "info"), 100)
            self._write_settings(tmp, {"sound_volume": True})
            self.assertEqual(load(tmp, "info"), 100)
            (Path(tmp) / "settings.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(load(tmp, "info"), 100)

    def test_scaled_wav_bytes_halves_the_amplitude(self) -> None:
        source = desktop_notify._bundled_wav("info")
        scaled = desktop_notify._scaled_wav_bytes(source, 50)
        self.assertIsNotNone(scaled)

        def peak(wav_bytes: bytes) -> int:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
                frames = wav.readframes(wav.getnframes())
            samples = array.array("h")
            samples.frombytes(frames)
            return max(abs(s) for s in samples)

        original_peak = peak(source.read_bytes())
        scaled_peak = peak(scaled)
        self.assertAlmostEqual(scaled_peak, original_peak / 2, delta=2)

    def test_volume_zero_is_muted_without_touching_any_backend(self) -> None:
        result = desktop_notify.play_sound("warning", volume=0)
        self.assertEqual(result, {"ok": True, "backend": "muted", "error": None})


if __name__ == "__main__":
    unittest.main()
