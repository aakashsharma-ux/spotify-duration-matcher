"""Whole-second duration rules shared by the matcher, reports and web server.

Windows Explorer's *Length* column comes from ``System.Media.Duration``: an
unsigned integer count of 100-nanosecond ticks.  ``PSFormatForDisplay`` turns
it into ``hh:mm:ss`` with plain integer division (``ticks // 10_000_000``), so
the fractional part is DROPPED: 122.099 s -> 1,220,990,000 ticks -> 122 s ->
0:02:02.

One exception, by request: a fraction of .95 s or more counts as the next whole
second (2:05.95 -> 2:06, ... 2:05.99 -> 2:06).  Every other fraction is still
dropped.

The sheet's Spotify durations are already whole seconds (M:SS).  Whole-second
comparisons therefore use ``windows_seconds`` for the *file* side.

The same rule is mirrored in ``templates/index.html`` (``winSec``).
"""

from __future__ import annotations

from typing import Optional

TICKS_PER_SECOND = 10_000_000
ROUND_UP_FROM_TICKS = 9_500_000      # fraction >= 0.95 s rounds up to the next second


def to_ticks(seconds: float) -> int:
    """Seconds -> whole 100 ns ticks (nearest tick, so float noise can't lose one)."""
    return int(round(float(seconds) * TICKS_PER_SECOND))


def windows_seconds(seconds: Optional[float]) -> Optional[int]:
    """File duration as whole seconds: ticks // 10^7, except a .95+ fraction rounds up."""
    if seconds is None:
        return None
    whole, frac = divmod(to_ticks(seconds), TICKS_PER_SECOND)
    return whole + 1 if frac >= ROUND_UP_FROM_TICKS else whole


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
