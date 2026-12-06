"""Unit tests for the bundled attention chimes and their generator."""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
