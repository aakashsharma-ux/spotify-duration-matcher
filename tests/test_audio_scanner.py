"""Tests for audio_scanner.py and duration_cache.py — album extraction & caching."""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.duration_cache import CACHE_SCHEMA_VERSION, DurationCache
from src.audio_scanner import (
    _extract_with_ffprobe,
    _extract_with_mutagen,
    scan_audio_files,
)


# ── DurationCache: album column ──────────────────────────────────────────────

class TestDurationCacheAlbum:
    def test_set_and_get_full_roundtrip(self, tmp_path):
        db = tmp_path / "cache.db"
        f = tmp_path / "song.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        with DurationCache(db) as cache:
            cache.set(f, 222.0, "Greatest Hits")
            duration, album, album_cached = cache.get_full(f)
        assert duration == 222.0
        assert album == "Greatest Hits"
        assert album_cached is True

    def test_legacy_row_reports_album_not_cached(self, tmp_path):
        """A row written by the pre-album schema (no album column at all,
        or a row inserted directly without one) must report
        album_is_cached=False so the caller knows to backfill it."""
        db = tmp_path / "cache.db"
        f = tmp_path / "song.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        stat = f.stat()

        # Simulate a cache created before album support existed: the
        # legacy schema, with a row inserted the old way.
        conn = sqlite3.connect(db)
        conn.execute(
            """CREATE TABLE duration_cache (
                   filepath TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
                   filesize INTEGER NOT NULL, duration REAL,
                   PRIMARY KEY (filepath, mtime_ns, filesize))"""
        )
        conn.execute(
            "INSERT INTO duration_cache (filepath, mtime_ns, filesize, duration) VALUES (?, ?, ?, ?)",
            (str(f.resolve()), stat.st_mtime_ns, stat.st_size, 222.0),
        )
        conn.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION}")  # current extractor, pre-album schema
        conn.commit()
        conn.close()

        with DurationCache(db) as cache:
            duration, album, album_cached = cache.get_full(f)
            assert duration == 222.0
            assert album is None
            assert album_cached is False

            # Backfill, as scan_audio_files would.
            cache.set_album(f, "Backfilled Album")
            duration2, album2, album_cached2 = cache.get_full(f)
            assert duration2 == 222.0  # untouched
            assert album2 == "Backfilled Album"
            assert album_cached2 is True

    def test_no_album_tag_is_cached_as_empty_not_none(self, tmp_path):
        """A file read fine but genuinely has no album tag: must be cached
        as "" so it reports album_is_cached=True (no repeated re-reads),
        distinct from a legacy row's None (not yet attempted)."""
        db = tmp_path / "cache.db"
        f = tmp_path / "song.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        with DurationCache(db) as cache:
            cache.set(f, 222.0, "")
            duration, album, album_cached = cache.get_full(f)
        assert album == ""
        assert album_cached is True


# ── scan_audio_files: album wiring ───────────────────────────────────────────

class TestScanAudioFilesAlbum:
    def test_new_file_gets_album_from_extraction(self, tmp_path):
        f = tmp_path / "The Troggs - Lover.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        with patch("src.audio_scanner.extract_duration", return_value=222.0), \
             patch("src.audio_scanner.extract_album", return_value="Best Of The Troggs"):
            results = scan_audio_files(tmp_path, recursive=False)
        assert len(results) == 1
        assert results[0]["album"] == "Best Of The Troggs"
        assert results[0]["duration"] == 222.0

    def test_cached_file_is_not_re_extracted(self, tmp_path):
        f = tmp_path / "The Troggs - Lover.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        with patch("src.audio_scanner.extract_duration", return_value=222.0) as mock_dur, \
             patch("src.audio_scanner.extract_album", return_value="Best Of The Troggs") as mock_alb:
            scan_audio_files(tmp_path, recursive=False)  # populates the cache
            assert mock_dur.call_count == 1
            assert mock_alb.call_count == 1

            results = scan_audio_files(tmp_path, recursive=False)  # second pass: cache hit
            assert mock_dur.call_count == 1  # unchanged — no re-extraction
            assert mock_alb.call_count == 1
        assert results[0]["album"] == "Best Of The Troggs"

    def test_legacy_cache_backfills_album_without_redoing_duration(self, tmp_path):
        """A cache DB from before album support must only cost one cheap
        album-only extraction on the next scan, never a full re-extraction
        of duration."""
        f = tmp_path / "The Troggs - Lover.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        stat = f.stat()
        db_path = tmp_path / ".duration_cache.db"

        conn = sqlite3.connect(db_path)
        conn.execute(
            """CREATE TABLE duration_cache (
                   filepath TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
                   filesize INTEGER NOT NULL, duration REAL,
                   PRIMARY KEY (filepath, mtime_ns, filesize))"""
        )
        conn.execute(
            "INSERT INTO duration_cache (filepath, mtime_ns, filesize, duration) VALUES (?, ?, ?, ?)",
            (str(f.resolve()), stat.st_mtime_ns, stat.st_size, 222.0),
        )
        conn.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION}")  # current extractor, pre-album schema
        conn.commit()
        conn.close()

        with patch("src.audio_scanner.extract_duration") as mock_dur, \
             patch("src.audio_scanner.extract_album", return_value="Backfilled Album") as mock_alb:
            results = scan_audio_files(tmp_path, recursive=False)

        mock_dur.assert_not_called()   # duration came from the legacy cache row
        mock_alb.assert_called_once()  # only the album needed a fresh read
        assert results[0]["duration"] == 222.0
        assert results[0]["album"] == "Backfilled Album"


class TestExtractionKeepsFullPrecision:
    """mutagen/ffprobe are the *only* duration source for every format other
    than MP3/WAV (windows_duration_seconds only computes those two), so if
    this fallback pre-rounds to 2 decimals before durations.py's tick-level
    whole-second logic runs, a true fraction like .9469 (should stay at the
    lower second) gets rounded up to .95 first and then wrongly crosses the
    .95 round-up boundary into the next second. Neither extractor may round."""

    def test_mutagen_returns_raw_unrounded_length(self, tmp_path):
        f = tmp_path / "song.flac"
        f.write_bytes(b"\x00")
        fake_audio = SimpleNamespace(info=SimpleNamespace(length=125.9469))
        with patch("mutagen.File", return_value=fake_audio):
            assert _extract_with_mutagen(f) == pytest.approx(125.9469, abs=1e-9)

    def test_ffprobe_returns_raw_unrounded_duration(self, tmp_path):
        f = tmp_path / "song.flac"
        f.write_bytes(b"\x00")
        fake_result = SimpleNamespace(stdout="125.946900\n")
        with patch("src.audio_scanner.subprocess.run", return_value=fake_result):
            assert _extract_with_ffprobe(f) == pytest.approx(125.9469, abs=1e-6)

    def test_mutagen_precision_matches_whole_second_decision(self, tmp_path):
        """End-to-end: a fraction below .95 must still read as the lower
        second even when mutagen is the only source (non-MP3/WAV format)."""
        from src.durations import windows_seconds

        f = tmp_path / "song.flac"
        f.write_bytes(b"\x00")
        fake_audio = SimpleNamespace(info=SimpleNamespace(length=125.9469))
        with patch("mutagen.File", return_value=fake_audio):
            dur = _extract_with_mutagen(f)
        assert windows_seconds(dur) == 125  # not 126 — the pre-.95 bug this guards against


class TestCacheInvalidatedForWindowsDurations:
    def test_rows_from_schema_v2_are_dropped(self, tmp_path):
        """A row cached under schema v2 (before the mutagen/ffprobe
        double-rounding fix) may hold a value wrong by up to a few
        hundredths of a second for non-MP3/WAV formats — it must be
        re-measured on the next scan, not silently carried forward."""
        db = tmp_path / "cache.db"
        f = tmp_path / "song.flac"
        f.write_bytes(b"\x00" * 100)
        stat = f.stat()
        conn = sqlite3.connect(db)
        conn.execute(
            """CREATE TABLE duration_cache (
                   filepath TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
                   filesize INTEGER NOT NULL, duration REAL,
                   PRIMARY KEY (filepath, mtime_ns, filesize))"""
        )
        conn.execute(
            "INSERT INTO duration_cache (filepath, mtime_ns, filesize, duration) VALUES (?, ?, ?, ?)",
            (str(f.resolve()), stat.st_mtime_ns, stat.st_size, 125.95),  # wrong — pre-fix value
        )
        conn.execute("PRAGMA user_version = 2")   # schema v2 — predates the precision fix
        conn.commit()
        conn.close()
        with DurationCache(db) as cache:
            assert cache.contains(f) is False   # dropped on open, must be re-measured

    def test_rows_from_older_extractor_are_dropped(self, tmp_path):
        db = tmp_path / "cache.db"
        f = tmp_path / "song.mp3"
        f.write_bytes(b"\xff\xfb" * 100)
        stat = f.stat()
        conn = sqlite3.connect(db)
        conn.execute(
            """CREATE TABLE duration_cache (
                   filepath TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
                   filesize INTEGER NOT NULL, duration REAL,
                   PRIMARY KEY (filepath, mtime_ns, filesize))"""
        )
        conn.execute(
            "INSERT INTO duration_cache (filepath, mtime_ns, filesize, duration) VALUES (?, ?, ?, ?)",
            (str(f.resolve()), stat.st_mtime_ns, stat.st_size, 222.0),
        )
        conn.commit()
        conn.close()   # user_version 0 = written by the old mutagen-first extractor
        with DurationCache(db) as cache:
            assert cache.contains(f) is False
            cache.set(f, 187.48, "")
        with DurationCache(db) as cache:   # reopening must NOT clear again
            assert cache.get(f) == 187.48
