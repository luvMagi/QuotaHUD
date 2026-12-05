"""Optional Pillow dependency gate for the `pixel-animator-v1` sprite stage.

The quota HUD itself is pure standard library. Only the pixel-art mascot stage
needs Pillow, for atlas slicing and `NEAREST` compositing. Resolving that import
once, here, keeps `python quotahud.py` runnable on a bare interpreter: when
Pillow is absent the stage degrades to the Placeholder Card instead of aborting
the whole program with an `ImportError` at module import time.

Consumers should import `Image` from this module rather than from `PIL`, and call
`require_pillow()` at the entry point of any code path that actually decodes or
composites pixels.
"""

from __future__ import annotations

from types import ModuleType

try:
    from PIL import Image
except ModuleNotFoundError:  # Pillow is optional; the stage degrades without it.
    Image = None  # type: ignore[assignment]

PILLOW_AVAILABLE: bool = Image is not None
PILLOW_MISSING_REASON = "Pillow not installed"
PILLOW_INSTALL_COMMAND = "pip install pillow"


class PillowUnavailableError(RuntimeError):
    """Raised when a sprite-stage code path needs Pillow but it is not installed."""


def require_pillow() -> ModuleType:
    """Return the Pillow `Image` module, failing loudly when Pillow is absent.

    Returns:
        The imported `PIL.Image` module.

    Raises:
        PillowUnavailableError: If Pillow is not installed in this interpreter.
    """
    if Image is None:
        raise PillowUnavailableError(
            f"{PILLOW_MISSING_REASON} - run `{PILLOW_INSTALL_COMMAND}` "
            "to enable the pixel-animator stage"
        )
    return Image
