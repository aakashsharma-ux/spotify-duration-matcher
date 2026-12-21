"""SQLite-backed duration cache.

Cache key: (absolute_path, mtime_ns, filesize_bytes)
This means a re-run on an unchanged file skips mutagen entirely.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 3   # 2 = Windows System.Media.Duration extraction
                           # 3 = fixed double-rounding in the mutagen/ffprobe
                           #     fallback (audio_scanner.py no longer rounds to
                           #     2 decimals before durations.py's tick logic
                           #     runs) — rows cached by v2 may hold a value
                           #     that's wrong by up to a few hundredths of a
                           #     second for any non-MP3/WAV format, so they
                           #     must be re-measured, not just carried over.

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS duration_cache (
    filepath  TEXT NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    filesize  INTEGER NOT NULL,
    duration  REAL,
    PRIMARY KEY (filepath, mtime_ns, filesize)
);
"""

# `album` was added after the original schema shipped. ALTER TABLE ... ADD
# COLUMN is the standard SQLite migration for this and is a no-op (raises
# OperationalError, which we swallow) on a database that already has it.
_MIGRATE_ALBUM_COLUMN_SQL = "ALTER TABLE duration_cache ADD COLUMN album TEXT"

LOOKUP_SQL = """
SELECT duration, album FROM duration_cache
WHERE filepath = ? AND mtime_ns = ? AND filesize = ?;
"""

INSERT_SQL = """
INSERT OR REPLACE INTO duration_cache (filepath, mtime_ns, filesize, duration, album)
VALUES (?, ?, ?, ?, ?);
"""

UPDATE_ALBUM_SQL = """
UPDATE duration_cache SET album = ?
WHERE filepath = ? AND mtime_ns = ? AND filesize = ?;
"""


class DurationCache:
    """Persistent SQLite cache mapping (path, mtime, size) → duration seconds."""

    def __init__(self, db_path: Path) -> None:
        """Open (or create) the SQLite database at *db_path*."""
        self._db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None

    def __enter__(self) -> "DurationCache":
        """Open the database connection."""
        self._conn = sqlite3.connect(self._db_path)
        self._conn.execute(CREATE_TABLE_SQL)
        try:
            self._conn.execute(_MIGRATE_ALBUM_COLUMN_SQL)
        except sqlite3.OperationalError:
            pass  # column already exists on a cache created before album support
        # Durations are now read the way Windows reads System.Media.Duration;
        # drop rows cached by the older extractor so they are re-measured.
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < CACHE_SCHEMA_VERSION:
            self._conn.execute("DELETE FROM duration_cache")
            self._conn.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION}")
        self._conn.commit()
        return self

    def __exit__(self, *_: object) -> None:
        """Close the database connection."""
        if self._conn:
            self._conn.commit()
            self._conn.close()
            self._conn = None

    def _cache_key(self, filepath: Path) -> tuple[str, int, int]:
        """Return (abs_path_str, mtime_ns, filesize) for *filepath*."""
        stat = filepath.stat()
        return (str(filepath.resolve()), stat.st_mtime_ns, stat.st_size)

    def get(self, filepath: Path) -> Optional[float]:
        """Return cached duration or None if not cached / stale."""
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        key = self._cache_key(filepath)
        cursor = self._conn.execute(LOOKUP_SQL, key)
        row = cursor.fetchone()
        if row is not None:
            logger.debug("Cache hit: %s", filepath.name)
            return row[0]  # may be None if extraction previously failed
        return None

    def get_full(self, filepath: Path) -> tuple[Optional[float], Optional[str], bool]:
        """Return (duration, album, album_is_cached) for *filepath*.

        album_is_cached is False for a row written before album caching
        existed (its ``album`` column is still NULL) — the caller should
        extract just the album tag and call set_album() to backfill it,
        without re-extracting (or re-caching) the duration. It's True for
        any row written since, even when the file genuinely has no album
        tag — that case is cached as "" (attempted, empty), not NULL.
        """
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        key = self._cache_key(filepath)
        cursor = self._conn.execute(LOOKUP_SQL, key)
        row = cursor.fetchone()
        if row is None:
            return None, None, False
        duration, album = row
        return duration, album, album is not None

    def set(self, filepath: Path, duration: Optional[float], album: Optional[str] = None) -> None:
        """Store *duration* (and optionally *album*) for *filepath* in the cache."""
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        key = self._cache_key(filepath)
        self._conn.execute(INSERT_SQL, (*key, duration, album))

    def set_album(self, filepath: Path, album: Optional[str]) -> None:
        """Backfill the ``album`` field on an existing cache row.

        Used when a row was cached before album extraction existed: the
        duration is already known good (same mtime/size), so only the
        album tag needs a (cheap) fresh read.
        """
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        key = self._cache_key(filepath)
        self._conn.execute(UPDATE_ALBUM_SQL, (album if album is not None else "", *key))

    def contains(self, filepath: Path) -> bool:
        """Return True if a cache entry exists for *filepath* (may hold None)."""
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        key = self._cache_key(filepath)
        cursor = self._conn.execute(
            "SELECT 1 FROM duration_cache WHERE filepath=? AND mtime_ns=? AND filesize=?",
            key,
        )
        return cursor.fetchone() is not None

    def clear(self) -> None:
        """Remove all entries from the cache."""
        if self._conn is None:
            raise RuntimeError("DurationCache must be used as a context manager.")
        self._conn.execute("DELETE FROM duration_cache")
        self._conn.commit()
        logger.info("Duration cache cleared.")
