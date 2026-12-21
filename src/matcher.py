"""Fuzzy matching engine: assign audio files to sheet rows.

Scoring formula (no album data available on either side):
  combined_score = 0.6 × title_match + 0.4 × artist_match

Scoring formula (album known for both the file and the sheet row):
  combined_score = 0.5 × title_match + 0.3 × artist_match + 0.2 × album_match

Album only sharpens the score when it's known on BOTH sides — most
downloaded files and many sheet rows won't have one, and penalising a
match for a blank field neither side ever claimed to have would make
things worse, not better. When present, it mainly helps break ties
between two sheet rows that share a title (e.g. a song that appears on
both a studio album and a live album).

A SECOND, independent algorithm also runs for every file: a raw
whole-filename fuzzy match against the sheet row's title+artist+album,
unconstrained by the PATTERNS registry's artist/title split. A filename
from a downloader site not covered by any registered pattern can still
score well here, as long as the right words are present somewhere in the
name — it doesn't need the registry to have parsed it correctly. The
two algorithms are independent candidates; whichever scores higher for
a given file/row pair wins.

Score = 0–100. Files below threshold → UNMATCHED.
One-to-one greedy assignment; a file consumed for one track is not reused.

Returns
-------
match_tracks() → (match_table, unmatched_audio_files)
  match_table          – one dict per sheet row, in original sheet order
  unmatched_audio_files – audio files not assigned to any row
"""

from __future__ import annotations

import logging
import math
from typing import Optional

from rapidfuzz import fuzz

from .durations import whole_second_diff
from .filename_parser import file_candidates, is_short_name, normalise

logger = logging.getLogger(__name__)

TITLE_WEIGHT   = 0.6
ARTIST_WEIGHT  = 0.4

# Used instead of the pair above whenever an album is known for both the
# candidate and the sheet row — title and artist are discounted slightly
# to make room for it, not stacked on top (weights still sum to 1.0).
TITLE_WEIGHT_WITH_ALBUM  = 0.5
ARTIST_WEIGHT_WITH_ALBUM = 0.3
ALBUM_WEIGHT             = 0.2

RAW_FILENAME_PATTERN_NAME = "raw-filename-match"

# The raw whole-filename algorithm must clear this score on its own before
# it's allowed to raise the final result. token_set_ratio can hand an
# unrelated short filename a non-trivial score purely from a couple of
# incidentally shared common words/characters — e.g. "Some completely
# different song.mp3" against "Stone Shoe" / "Animal Logic" scores ~38,
# not 0. Without a floor, that noise could outscore a genuinely weak (and
# correctly weak) per-pattern parse. Genuine matches from an unrecognised
# downloader convention — the case this algorithm exists for — score well
# above this once the real title/artist words are present.
RAW_FILENAME_MIN_SCORE = 60.0

UNMATCHED_LABEL = "UNMATCHED"


def _combined_score(
    title_candidate: str,
    artist_candidate: str,
    sheet_title: str,
    sheet_artist: str,
    album_candidate: str = "",
    sheet_album: str = "",
) -> float:
    """Return weighted combined fuzzy score (0–100).

    Folds in an album comparison only when *album_candidate* and
    *sheet_album* are both non-empty; otherwise falls back to the
    original title/artist-only formula so behaviour (and every existing
    caller) is unchanged when album data isn't available.
    """
    t = fuzz.token_sort_ratio(normalise(title_candidate), normalise(sheet_title))
    a = fuzz.token_sort_ratio(normalise(artist_candidate), normalise(sheet_artist))
    if album_candidate and sheet_album:
        alb = fuzz.token_sort_ratio(normalise(album_candidate), normalise(sheet_album))
        return (
            TITLE_WEIGHT_WITH_ALBUM * t
            + ARTIST_WEIGHT_WITH_ALBUM * a
            + ALBUM_WEIGHT * alb
        )
    return TITLE_WEIGHT * t + ARTIST_WEIGHT * a


def combined_score(
    title_a: str,
    artist_a: str,
    title_b: str,
    artist_b: str,
    album_a: str = "",
    album_b: str = "",
) -> float:
    """Public wrapper around the weighted title/artist(/album) scorer.

    Same formula and weights as the internal sheet-row scorer above —
    exposed under a public name so other modules (e.g. ``dedupe.py``,
    which scores audio-file-to-audio-file rather than audio-file-to-
    sheet-row) can reuse it without depending on a private symbol.
    ``_combined_score`` stays as-is so existing tests that patch it
    directly keep working unchanged. The album params are optional and
    default to "" (no album comparison) for the same reason.
    """
    return _combined_score(title_a, artist_a, title_b, artist_b, album_a, album_b)


def _raw_filename_score(
    filename: str,
    sheet_title: str,
    sheet_artist: str,
    sheet_album: str = "",
) -> float:
    """Second matching algorithm: whole-filename vs. whole-sheet-row.

    Unlike ``_combined_score``, this never calls ``parse_filename()`` or
    relies on the PATTERNS registry splitting the name into an artist
    half and a title half — it fuzzy-matches the *entire* normalised
    filename against the sheet row's title+artist(+album) as one blob.
    ``token_set_ratio`` is used (rather than ``token_sort_ratio``) because
    it ignores extra/duplicate words instead of penalising them, which
    suits a filename that may carry extra junk (site tag, track number,
    bracketed annotations) that no registered pattern strips for it.

    This is a deliberately independent second opinion: a filename from a
    downloader site with no matching entry in ``PATTERNS`` can still
    score well here purely because the right words appear somewhere in
    it, even though the registry-based parse found nothing usable.
    """
    blob = " ".join(part for part in (sheet_title, sheet_artist, sheet_album) if part)
    if not blob:
        return 0.0
    return fuzz.token_set_ratio(normalise(filename), normalise(blob))


def _best_score_for_file(
    audio_file: dict,
    sheet_title: str,
    sheet_artist: str,
    sheet_row: Optional[int] = None,
    sheet_album: str = "",
) -> tuple[float, str]:
    """Return (best_combined_score, pattern_name) for one audio file.

    Considers every pattern-parsed (artist, title) candidate scored
    against (title, artist, album), AND the independent raw-filename
    algorithm above — the single best score across both wins.
    """
    candidates  = file_candidates(audio_file)
    file_album  = audio_file.get("album") or ""
    best: float = 0.0
    best_pattern = ""

    # Try to extract leading track number
    from pathlib import Path as _Path
    import re as _re
    filename = _Path(audio_file["path"]).name
    m = _re.match(r"^(\d{1,3})[\.\s\-]+", filename)
    file_track_num = int(m.group(1)) if m else None
    short = is_short_name(audio_file["path"])

    for pattern_name, artist_cand, title_cand in candidates:
        score = _combined_score(
            title_cand, artist_cand, sheet_title, sheet_artist,
            file_album, sheet_album,
        )
        if sheet_row is not None and file_track_num == sheet_row and score >= 30.0:
            score = 100.0
        if score > best:
            best = score
            best_pattern = pattern_name

    raw_score = 0.0 if short else _raw_filename_score(filename, sheet_title, sheet_artist, sheet_album)
    if raw_score >= RAW_FILENAME_MIN_SCORE and raw_score > best:
        best = raw_score
        best_pattern = RAW_FILENAME_PATTERN_NAME

    return best, best_pattern


def _compute_diff_and_flag(
    file_dur: Optional[float],
    spotify_dur: Optional[float],
    tolerance: float,
    use_microseconds: bool = True,
    rounding: Optional[str] = None,
) -> tuple[Optional[float], bool]:
    """Return (precise_diff_seconds, is_flagged).

    When use_microseconds=False the file duration is read the way Windows
    Explorer shows it (whole seconds, fraction rounded up — see
    src/durations.py) and compared with the whole-second Spotify duration,
    so a file of 5:03.8 (Explorer: 5:03) against Spotify 5:03 gives
    diff=0.80 but flag=False.  How the fraction is treated is the
    ``rounding`` mode (floor by default).  The stored diff is always the precise float
    so toggling the option client-side doesn't require a re-analysis.
    """
    if file_dur is None or spotify_dur is None:
        return None, False
    precise_diff = round(file_dur - spotify_dur, 2)
    if use_microseconds:
        compare_diff = precise_diff
    else:
        compare_diff = float(whole_second_diff(file_dur, spotify_dur, rounding))
    flagged = abs(compare_diff) > tolerance
    return precise_diff, flagged


def match_tracks(
    sheet_rows: list[dict],
    audio_files: list[dict],
    threshold: int = 55,
    tolerance: float = 0.0,
    use_microseconds: bool = True,
    rounding: Optional[str] = None,
) -> tuple[list[dict], list[dict]]:
    """Match each sheet row to the best available audio file.

    Returns
    -------
    (match_table, unmatched_audio_files)
      match_table          – one result dict per sheet row, sheet order preserved
      unmatched_audio_files – audio files whose ``used`` flag remains False
    """
    available: list[dict] = [dict(f, used=False) for f in audio_files]
    results: list[dict] = []

    for track in sheet_rows:
        sheet_title  = track.get("track_title", "")
        sheet_artist = track.get("artist_name", "")
        sheet_album  = track.get("album", "")
        spotify_dur  = track.get("spotify_dur")

        # Score every unused file
        scored: list[tuple[float, int, str]] = []
        for idx, af in enumerate(available):
            if af["used"]:
                continue
            score, pattern = _best_score_for_file(
                af, sheet_title, sheet_artist, track["sheet_row"], sheet_album,
            )
            scored.append((score, idx, pattern))

        scored.sort(key=lambda x: x[0], reverse=True)

        if scored and scored[0][0] >= threshold:
            best_score, best_idx, best_pattern = scored[0]

            # Collision warning
            if len(scored) > 1 and scored[1][0] >= threshold:
                logger.warning(
                    "Score collision on '%s': %.1f vs %.1f",
                    sheet_title, scored[0][0], scored[1][0],
                )

            af = available[best_idx]
            af["used"] = True
            file_dur   = af["duration"]
            diff, flagged = _compute_diff_and_flag(
                file_dur, spotify_dur, tolerance, use_microseconds, rounding
            )

            if af["status"] == "READ_ERROR":
                row_status = "READ_ERROR"
            elif spotify_dur is None:
                row_status = "INFO_ONLY"
            elif flagged:
                row_status = "MISMATCH"
            else:
                row_status = "OK"

            results.append({
                "sheet_row":      track["sheet_row"],
                "track_title":    sheet_title,
                "artist_name":    sheet_artist,
                "album":          track.get("album", ""),
                "spotify_link":   track.get("spotify_link", ""),
                "spotify_dur":    spotify_dur,
                "spotify_dur_raw":track.get("spotify_dur_raw", ""),
                "matched_file":   af["path"],
                "file_dur":       file_dur,
                "file_album":     af.get("album", ""),
                "diff":           diff,
                "flag_gt1s":      flagged,
                "match_score":    round(best_score, 1),
                "match_pattern":  best_pattern,
                "status":         row_status,
                "suggested_rename": "",
            })
        else:
            results.append({
                "sheet_row":      track["sheet_row"],
                "track_title":    sheet_title,
                "artist_name":    sheet_artist,
                "album":          track.get("album", ""),
                "spotify_link":   track.get("spotify_link", ""),
                "spotify_dur":    spotify_dur,
                "spotify_dur_raw":track.get("spotify_dur_raw", ""),
                "matched_file":   None,
                "file_dur":       None,
                "file_album":     None,
                "diff":           None,
                "flag_gt1s":      False,
                "match_score":    round(scored[0][0], 1) if scored else 0.0,
                "match_pattern":  "",
                "status":         UNMATCHED_LABEL,
                "suggested_rename": "",
            })

    unmatched_audio = [f for f in available if not f["used"]]
    compute_unmatched_status(unmatched_audio, sheet_rows)

    matched    = sum(1 for r in results if r["status"] != UNMATCHED_LABEL)
    mismatched = sum(1 for r in results if r["flag_gt1s"])
    logger.info(
        "Match: %d/%d matched, %d mismatched, %d unmatched rows, %d unused audio files",
        matched, len(results), mismatched,
        len(results) - matched, len(unmatched_audio),
    )
    return results, unmatched_audio


def compute_unmatched_status(
    unmatched_audio: list[dict],
    sheet_rows: list[dict],
) -> list[dict]:
    """Calculate best match score and match status for unmatched audio files."""
    for af in unmatched_audio:
        max_score = 0.0
        for track in sheet_rows:
            sheet_title  = track.get("track_title", "")
            sheet_artist = track.get("artist_name", "")
            sheet_album  = track.get("album", "")
            score, _ = _best_score_for_file(
                af, sheet_title, sheet_artist, track.get("sheet_row", 0), sheet_album,
            )
            if score > max_score:
                max_score = score
        af["best_match_score"] = round(max_score, 1)
        # Classify as NOT_IN_CSV if score is extremely low (e.g. < 30)
        af["match_status"] = "NOT_IN_CSV" if max_score < 30.0 else "NO_MATCH"
        if is_short_name(af["path"]) and not af.get("title"):
            af["match_status"] = "SHORT_NAME"
    return unmatched_audio
