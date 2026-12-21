"""Scan a directory for audio files and extract their durations.

Uses mutagen for metadata, with ffprobe fallback.
Uncached files are processed concurrently via ThreadPoolExecutor for speed.
"""

from __future__ import annotations

import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

from .filename_parser import is_short_name
from .windows_duration import windows_duration_seconds

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".flac", ".wav", ".aac", ".m4a", ".ogg",
     ".opus", ".wma", ".ape", ".aiff", ".alac"}
)

# Limit concurrent duration-extraction threads (I/O bound; 8 is a safe default)
MAX_WORKERS = min(8, (os.cpu_count() or 2))


def _extract_with_mutagen(path: Path) -> Optional[float]:
    """Return duration in seconds via mutagen, or None on failure.

    Returns the value at mutagen's own precision (no rounding here): this is
    the only duration source for every non-MP3/WAV format (FLAC, M4A, AAC,
    OGG, OPUS, WMA, APE, AIFF, ALAC — windows_duration_seconds only computes
    MP3/WAV itself), so rounding it to, say, 2 decimal places before it ever
    reaches durations.py's tick-level whole-second logic can flip a file
    across the .95 round-up boundary (e.g. true 125.9469 -> rounded 125.95 ->
    wrongly reads as 126s instead of 125s). durations.to_ticks() does its own
    single, correct rounding to the nearest 100 ns tick, so nothing upstream
    of it should round at all.
    """
    try:
        from mutagen import File as MutagenFile  # type: ignore
    except ImportError:
        return None
    try:
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return None
        info = getattr(audio, "info", None)
        if info is None:
            return None
        dur = getattr(info, "length", None)
        return float(dur) if dur is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("mutagen error on %s: %s", path.name, exc)
    return None


def _extract_with_ffprobe(path: Path) -> Optional[float]:
    """Return duration in seconds via ffprobe subprocess fallback.

    No rounding here either (see _extract_with_mutagen) — ffprobe's printed
    duration already carries microsecond-level precision; keep it all so the
    whole-second decision in durations.py sees the true fraction.
    """
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            capture_output=True, text=True, timeout=15,
        )
        raw = result.stdout.strip()
        if raw and raw != "N/A":
            return float(raw)
    except FileNotFoundError:
        logger.debug("ffprobe not found on PATH.")
    except (subprocess.TimeoutExpired, ValueError) as exc:
        logger.debug("ffprobe error on %s: %s", path.name, exc)
    return None


def extract_duration(path: Path) -> Optional[float]:
    """Extract audio duration (float seconds); returns None on total failure.

    Tries Windows' own ``System.Media.Duration`` first (the number Explorer's
    Length column is built from), then mutagen, then ffprobe.
    """
    dur = windows_duration_seconds(path)
    if dur is not None:
        return dur
    dur = _extract_with_mutagen(path)
    if dur is not None:
        return dur
    return _extract_with_ffprobe(path)


def _extract_album_with_mutagen(path: Path) -> Optional[str]:
    """Return the embedded 'album' tag via mutagen.

    Returns "" (not None) when the file reads fine but simply has no album
    tag — distinct from None, which means extraction itself failed and a
    fallback (or a later retry) should be tried instead.
    """
    try:
        from mutagen import File as MutagenFile  # type: ignore
    except ImportError:
        return None
    try:
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return None
        tags = getattr(audio, "tags", None)
        if tags is None:
            return ""
        album_values = tags.get("album") if hasattr(tags, "get") else None
        if album_values:
            return str(album_values[0]).strip()
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("mutagen album error on %s: %s", path.name, exc)
    return None


def _extract_album_with_ffprobe(path: Path) -> Optional[str]:
    """Return the embedded 'album' tag via ffprobe subprocess fallback."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error",
             "-show_entries", "format_tags=album",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            capture_output=True, text=True, timeout=15,
        )
        return result.stdout.strip()
    except FileNotFoundError:
        logger.debug("ffprobe not found on PATH.")
    except subprocess.TimeoutExpired as exc:
        logger.debug("ffprobe album error on %s: %s", path.name, exc)
    return None


def extract_album(path: Path) -> Optional[str]:
    """Extract the embedded album tag ("" if the file has none); None on total failure."""
    album = _extract_album_with_mutagen(path)
    if album is not None:
        return album
    return _extract_album_with_ffprobe(path)


def extract_title_artist(path: Path) -> tuple[str, str]:
    """Return the embedded (title, artist) tags, or "" for any that are missing."""
    try:
        from mutagen import File as MutagenFile  # type: ignore

        tags = getattr(MutagenFile(path, easy=True), "tags", None) or {}
        return tuple(
            str((tags.get(k) or [""])[0]).strip() for k in ("title", "artist")
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("mutagen title/artist error on %s: %s", path.name, exc)
    return "", ""


def _is_audio_file(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTENSIONS


def scan_audio_files(
    audio_dir: Path,
    recursive: bool = True,
    cache_db_name: str = ".duration_cache.db",
) -> list[dict]:
    """Scan *audio_dir* for audio files; return list of file dicts.

    Cached files are loaded instantly. Uncached files are extracted
    concurrently (up to MAX_WORKERS threads) then written back to cache.
    Paths are always resolved to absolute form so downstream rename/reassign
    operations remain valid even if the process's working directory changes.
    """
    from .duration_cache import DurationCache

    audio_dir = audio_dir.resolve()
    cache_db_path = audio_dir / cache_db_name
    glob_pattern  = "**/*" if recursive else "*"
    candidates    = [
        p.resolve() for p in audio_dir.glob(glob_pattern)
        if p.is_file() and _is_audio_file(p)
    ]
    logger.info("Found %d audio files in %s", len(candidates), audio_dir)

    results: list[dict] = []

    def _extract_both(p: Path) -> tuple[Optional[float], Optional[str]]:
        return extract_duration(p), extract_album(p)

    with DurationCache(cache_db_path) as cache:
        # ── Separate cached vs uncached ──────────────────────────────────
        pre_cached:      dict[str, tuple[Optional[float], Optional[str]]] = {}
        uncached:        list[Path] = []   # no cache row at all — need both
        album_only:      list[Path] = []   # duration cached; album predates that column

        for path in candidates:
            duration, album, album_cached = cache.get_full(path)
            if not cache.contains(path):
                uncached.append(path)
            elif not album_cached:
                pre_cached[str(path)] = (duration, None)
                album_only.append(path)
            else:
                pre_cached[str(path)] = (duration, album)

        # ── Concurrently extract duration+album for brand-new files ───────
        newly_extracted: dict[str, tuple[Optional[float], Optional[str]]] = {}
        if uncached:
            workers = min(MAX_WORKERS, len(uncached))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(_extract_both, p): p for p in uncached}
                for fut in as_completed(future_map):
                    path = future_map[fut]
                    try:
                        dur, album = fut.result(timeout=30)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Metadata extraction failed for %s: %s", path.name, exc)
                        dur, album = None, None
                    newly_extracted[str(path)] = (dur, album)
                    cache.set(path, dur, album)

        # ── Backfill album only, for rows cached before album support ──────
        if album_only:
            workers = min(MAX_WORKERS, len(album_only))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(extract_album, p): p for p in album_only}
                for fut in as_completed(future_map):
                    path = future_map[fut]
                    try:
                        album = fut.result(timeout=30)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Album backfill failed for %s: %s", path.name, exc)
                        album = None
                    duration, _ = pre_cached[str(path)]
                    pre_cached[str(path)] = (duration, album)
                    cache.set_album(path, album)

        # ── Build result list in original scan order ──────────────────────
        all_metadata = {**pre_cached, **newly_extracted}
        for path in candidates:
            duration, album = all_metadata.get(str(path), (None, None))
            results.append({
                "path":      str(path),
                "filename":  path.name,
                "extension": path.suffix.lower(),
                "duration":  duration,
                "album":     album or "",
                "status":    "READ_ERROR" if duration is None else "OK",
                "used":      False,
            })
            if is_short_name(str(path)):
                results[-1]["title"], results[-1]["artist"] = extract_title_artist(path)

    logger.info("Duration extraction complete: %d files.", len(results))
    return results
