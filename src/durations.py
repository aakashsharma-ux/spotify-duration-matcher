"""Whole-second duration rules shared by the matcher, reports and web server.

Windows Explorer's *Length* column comes from ``System.Media.Duration``: an
unsigned integer count of 100-nanosecond ticks.  ``PSFormatForDisplay`` turns
it into ``hh:mm:ss`` with plain integer division (``ticks // 10_000_000``), so
the fractional part is DROPPED, never rounded: 122.099 s -> 1,220,990,000
ticks -> 122 s -> 0:02:02.

The sheet's Spotify durations are already whole seconds (M:SS).  Whole-second
comparisons therefore use ``windows_seconds`` for the *file* side.

The same rule is mirrored in ``templates/index.html`` (``winSec``).
"""

from __future__ import annotations

from typing import Optional

TICKS_PER_SECOND = 10_000_000


def to_ticks(seconds: float) -> int:
    """Seconds -> whole 100 ns ticks (nearest tick, so float noise can't lose one)."""
    return int(round(float(seconds) * TICKS_PER_SECOND))


def windows_seconds(seconds: Optional[float]) -> Optional[int]:
    """File duration as whole seconds exactly as Explorer shows it (ticks // 10^7)."""
    if seconds is None:
        return None
    return to_ticks(seconds) // TICKS_PER_SECOND


def spotify_seconds(seconds: Optional[float]) -> Optional[int]:
    """Spotify duration as whole seconds (the sheet stores M:SS, so this is a no-op)."""
    if seconds is None:
        return None
    return to_ticks(seconds) // TICKS_PER_SECOND


def whole_second_diff(file_dur: Optional[float], spotify_dur: Optional[float]) -> Optional[int]:
    """Windows-style file seconds minus Spotify seconds, or None if either is missing."""
    if file_dur is None or spotify_dur is None:
        return None
    return windows_seconds(file_dur) - spotify_seconds(spotify_dur)


def format_windows_mmss(seconds: Optional[float]) -> str:
    """"M:SS" exactly as Explorer would show the file's Length ("" if unknown)."""
    if seconds is None:
        return ""
    minutes, secs = divmod(max(windows_seconds(seconds), 0), 60)
    return f"{minutes}:{secs:02d}"
