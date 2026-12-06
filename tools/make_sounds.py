"""Synthesize the three bundled QuotaHUD attention chimes (info / warning / error).

The committed WAVs under `sounds/` are generated artifacts; this script is their
reproducible source. The recipes below are pure math (no randomness), so a rerun
produces byte-identical files. Regenerate after changing a recipe:

    python tools/make_sounds.py

Design intent (distinct from any OS system sound so they cannot be confused):
- info:    two quick ascending chime notes -- "a task finished, FYI".
- warning: two pings then a held rising note -- "the user must make a choice".
- error:   two darker descending notes (tritone) -- "something failed".
"""
from __future__ import annotations

import argparse
import math
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 44100
PEAK = 0.8  # normalization target; leaves headroom so the OS mixer never clips

# Each partial is (multiple of the fundamental, relative amplitude).
# Bell-like, consonant overtones for the friendly sounds.
CHIME_PARTIALS: tuple[tuple[float, float], ...] = ((1.0, 1.0), (2.0, 0.22), (3.0, 0.08))
# Slightly inharmonic overtones read as tense/negative without being harsh.
DARK_PARTIALS: tuple[tuple[float, float], ...] = ((1.0, 1.0), (2.0, 0.45), (2.9, 0.2), (4.1, 0.08))

# One note: (start seconds, fundamental Hz, note length seconds, partials).
Note = tuple[float, float, float, tuple[tuple[float, float], ...]]

RECIPES: dict[str, tuple[Note, ...]] = {
    "info": (
        (0.00, 783.99, 0.18, CHIME_PARTIALS),   # G5
        (0.14, 1046.50, 0.34, CHIME_PARTIALS),  # C6 -- rising fourth, "done"
    ),
    "warning": (
        (0.00, 880.00, 0.14, CHIME_PARTIALS),   # A5
        (0.20, 880.00, 0.14, CHIME_PARTIALS),   # A5 -- repeated ping asks for attention
        (0.42, 1174.66, 0.40, CHIME_PARTIALS),  # D6 -- rising end reads as a question
    ),
    "error": (
        (0.00, 523.25, 0.26, DARK_PARTIALS),    # C5
        (0.28, 369.99, 0.46, DARK_PARTIALS),    # F#4 -- descending tritone, "wrong"
    ),
}


def synth_note(
    freq_hz: float,
    duration_s: float,
    partials: tuple[tuple[float, float], ...],
    *,
    attack_s: float = 0.004,
) -> list[float]:
    """Render one decaying note as raw float samples.

    Args:
        freq_hz: Fundamental frequency.
        duration_s: Note length; the exponential decay is scaled so the tail
            is inaudible by the end.
        partials: (frequency multiple, relative amplitude) pairs to sum.
        attack_s: Linear fade-in that removes the onset click.

    Returns:
        Unnormalized samples in the [-sum(amplitudes), +sum(amplitudes)] range.
    """
    count = int(duration_s * SAMPLE_RATE)
    samples: list[float] = []
    for i in range(count):
        t = i / SAMPLE_RATE
        envelope = min(t / attack_s, 1.0) * math.exp(-t / (duration_s * 0.3))
        value = sum(
            amplitude * math.sin(2.0 * math.pi * freq_hz * multiple * t)
            for multiple, amplitude in partials
        )
        samples.append(envelope * value)
    return samples


def render(notes: tuple[Note, ...]) -> list[float]:
    """Mix a recipe's notes into one normalized sample buffer."""
    total_s = max(start + length for start, _, length, _ in notes) + 0.05
    buffer = [0.0] * int(total_s * SAMPLE_RATE)
    for start_s, freq_hz, length_s, partials in notes:
        offset = int(start_s * SAMPLE_RATE)
        for i, sample in enumerate(synth_note(freq_hz, length_s, partials)):
            buffer[offset + i] += sample
    peak = max(abs(s) for s in buffer) or 1.0
    scale = PEAK / peak
    return [s * scale for s in buffer]


def write_wav(path: Path, samples: list[float]) -> None:
    """Write float samples as a 16-bit mono little-endian WAV file."""
    ints = [max(-32767, min(32767, round(s * 32767))) for s in samples]
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(struct.pack(f"<{len(ints)}h", *ints))


def build_all(out_dir: Path) -> list[Path]:
    """Render every recipe into out_dir; return the written paths."""
    written: list[Path] = []
    for kind, notes in RECIPES.items():
        target = out_dir / f"{kind}.wav"
        write_wav(target, render(notes))
        written.append(target)
    return written


def main() -> None:
    """CLI entry: render the chimes (default target: the repo's sounds/)."""
    default_out = Path(__file__).resolve().parents[1] / "sounds"
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", type=Path, default=default_out,
        help=f"output directory (default: {default_out})",
    )
    args = parser.parse_args()
    for path in build_all(args.out):
        print(path)


if __name__ == "__main__":
    main()
