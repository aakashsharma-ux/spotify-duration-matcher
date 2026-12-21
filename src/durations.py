"""Whole-second duration rules shared by the matcher, reports and web server.

Windows Explorer lists an audio file's *Length* in whole seconds.  The sheet's
Spotify durations are already whole seconds (M:SS).  So whole-second
comparisons turn the *file* length into whole seconds the way Explorer does.

How Explorer treats the fraction is selectable ("Windows length rounding" in
the UI, ``duration_rounding`` in config.yaml):

  floor  - drop the fraction        (3:44.9 -> 3:44)   <- default
  round  - nearest second           (3:44.5 -> 3:45)
  ceil   - always round up          (3:44.1 -> 3:45)

The same rule is mirrored in ``templates/index.html`` (``winSec``).
"""

from __future__ import annotations

import math
from typing import Optional

ROUNDING_MODES = ("floor", "round", "ceil")
DEFAULT_ROUNDING = "floor"


def normalise_rounding(mode: Optional[str]) -> str:
    """Return a valid rounding mode; anything unknown/missing -> the default."""
    m = (mode or "").strip().lower()
    return m if m in ROUNDING_MODES else DEFAULT_ROUNDING


def windows_seconds(seconds: Optional[float], mode: Optional[str] = None) -> Optional[int]:
    """File duration as whole seconds, the way Windows Explorer lists it."""
    if seconds is None:
        return None
    # Stored durations are rounded to 2 dp; round again so float noise such as
    # 222.00000000000003 can never tip a whole-second file up by a second.
    s = round(float(seconds), 2)
    mode = normalise_rounding(mode)
    if mode == "ceil":
        return int(math.ceil(s))
    if mode == "round":
        return int(math.floor(s + 0.5))
    return int(math.floor(s))


def spotify_seconds(seconds: Optional[float]) -> Optional[int]:
    """Spotify duration as whole seconds (the sheet stores M:SS, so this is a no-op)."""
    if seconds is None:
        return None
    return int(math.floor(round(float(seconds), 2)))


def whole_second_diff(
    file_dur: Optional[float], spotify_dur: Optional[float], mode: Optional[str] = None
) -> Optional[int]:
    """Windows-style file seconds minus Spotify seconds, or None if either is missing."""
    if file_dur is None or spotify_dur is None:
        return None
    return windows_seconds(file_dur, mode) - spotify_seconds(spotify_dur)


def format_windows_mmss(seconds: Optional[float], mode: Optional[str] = None) -> str:
    """"M:SS" exactly as Explorer would show the file's Length ("" if unknown)."""
    if seconds is None:
        return ""
    minutes, secs = divmod(max(windows_seconds(seconds, mode), 0), 60)
    return f"{minutes}:{secs:02d}"
