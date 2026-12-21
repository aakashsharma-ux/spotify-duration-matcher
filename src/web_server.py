"""Flask web server — multi-user session-based architecture.

Each browser tab gets a UUID session token (stored in localStorage, sent as
the X-Session-Id request header). Sessions are stored in a thread-safe
in-memory store with a 1-hour TTL, supporting 80-90 concurrent users.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Optional

from flask import Flask, after_this_request, jsonify, render_template, request, send_file

from .audio_scanner import AUDIO_EXTENSIONS, scan_audio_files, extract_duration
from .duration_cache import DurationCache
from .durations import normalise_rounding, whole_second_diff
from .filename_parser import is_short_name
from .dedupe import find_duplicate_groups, build_duplicate_map, remap_duplicate_map, DEFAULT_DUPLICATE_THRESHOLD
from .matcher import match_tracks, compute_unmatched_status
from .renamer import rename_matched_files
from .reporter import (
    export_csv_report, _row_to_csv_dict, CSV_COLUMNS, _write_missing_sections,
    read_raw_csv_template, build_updated_info_rows,
)
from .sheet_loader import load_sheet

logger = logging.getLogger(__name__)

_MAX_FILENAME_BYTES = 200  # stay well under the common 255-byte filesystem limit


def _safe_filename(raw_name: str, max_bytes: int = _MAX_FILENAME_BYTES) -> str:
    """Shorten *raw_name* if it's too long for the filesystem.

    Downloader sites often bake the full artist + title + tags into the
    filename, which can exceed the ~255-byte limit most filesystems enforce
    per path segment (OSError: File name too long). Counting matters by
    UTF-8 bytes, not characters, since a long name full of accented or
    non-Latin characters can blow the limit well before 255 *characters*.

    The extension is always preserved. When truncation happens, a short
    hash of the original name is appended so two different long names that
    share the same first `max_bytes` don't collide on save.
    """
    stem, ext = os.path.splitext(raw_name)
    if len(raw_name.encode("utf-8", "ignore")) <= max_bytes:
        return raw_name

    digest = hashlib.sha1(raw_name.encode("utf-8", "ignore")).hexdigest()[:8]
    suffix = f" ({digest})"
    ext_bytes    = ext.encode("utf-8", "ignore")
    suffix_bytes = suffix.encode("utf-8", "ignore")
    budget = max(max_bytes - len(ext_bytes) - len(suffix_bytes), 1)

    # Truncate the stem to `budget` bytes without splitting a multi-byte
    # UTF-8 character in half.
    stem_bytes = stem.encode("utf-8", "ignore")[:budget]
    while stem_bytes:
        try:
            stem_bytes.decode("utf-8")
            break
        except UnicodeDecodeError:
            stem_bytes = stem_bytes[:-1]

    return stem_bytes.decode("utf-8", "ignore") + suffix + ext


MAX_UPLOAD_MB     = 150        # per REQUEST ceiling — the browser splits large
                                # audio selections into small chunked requests
                                # (see templates/index.html), so this only needs
                                # to comfortably cover one chunk, not everything
                                # at once. Keeps a single bad request from ever
                                # trying to buffer close to this box's 512MB RAM.
SESSION_TTL_SEC   = 3600       # 1 hour idle timeout
MAX_SESSIONS      = 300        # upper bound for memory safety
API               = "/api"

# ── Thread-safe session store ──────────────────────────────────────────────

class SessionStore:
    """LRU session store with TTL eviction; fully thread-safe.

    Sessions can own server-created temp directories (e.g. uploaded audio
    files, generated download zips). These are tracked separately from
    user-supplied real paths so eviction never deletes a user's own folder.
    """

    def __init__(self, max_sessions: int = MAX_SESSIONS, ttl: int = SESSION_TTL_SEC) -> None:
        self._store: OrderedDict[str, dict] = OrderedDict()
        self._lock  = threading.Lock()
        self._max   = max_sessions
        self._ttl   = ttl

    @staticmethod
    def _cleanup_resources(sess: dict) -> None:
        """Remove server-owned temp directories tied to *sess*.

        Only ever removes directories explicitly tracked under
        "_owned_audio_dir" (set by the upload-audio endpoint, never by a
        user-typed folder path), so a real personal music folder can never
        be deleted by eviction.
        """
        owned_dir = sess.get("_owned_audio_dir")
        if owned_dir:
            shutil.rmtree(owned_dir, ignore_errors=True)

    def _evict(self) -> None:
        """Remove expired sessions and clean up their temp resources.

        Must be called under lock.
        """
        cutoff  = time.monotonic() - self._ttl
        expired = [sid for sid, v in self._store.items() if v["ts"] < cutoff]
        for sid in expired:
            self._cleanup_resources(self._store[sid])
            del self._store[sid]

    def get_or_create(self, session_id: str) -> dict:
        """Return the session data dict for *session_id*, creating if absent."""
        with self._lock:
            self._evict()
            if session_id not in self._store:
                if len(self._store) >= self._max:
                    _, evicted = self._store.popitem(last=False)   # evict LRU
                    self._cleanup_resources(evicted)
                self._store[session_id] = {
                    "ts":               time.monotonic(),
                    "match_table":      [],
                    "audio_files":      [],
                    "audio_dir":        "",
                    "gsheet_obj":       None,
                    "_owned_audio_dir": None,
                }
            else:
                self._store[session_id]["ts"] = time.monotonic()
                self._store.move_to_end(session_id)
            return self._store[session_id]

    @property
    def active_count(self) -> int:
        with self._lock:
            self._evict()
            return len(self._store)


_store = SessionStore()


def _session(fn):
    """Decorator that injects the caller's session dict as ``sess``."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        sid = request.headers.get("X-Session-Id", "default")
        kwargs["sess"] = _store.get_or_create(sid)
        return fn(*args, **kwargs)
    return wrapper


# ── Rename format registry ─────────────────────────────────────────────────

RENAME_FORMATS: dict[str, str] = {
    "001 - Title - Artist": "{idx:03d} - {title} - {artist}{ext}",
    "001 - Artist - Title": "{idx:03d} - {artist} - {title}{ext}",
    "Title - Artist":       "{title} - {artist}{ext}",
    "Artist - Title":       "{artist} - {title}{ext}",
    "001 - Title":          "{idx:03d} - {title}{ext}",
    "001 - Artist":         "{idx:03d} - {artist}{ext}",
    "Title":                "{title}{ext}",
    "Artist - Title (no serial)": "{artist} - {title}{ext}",
}


def create_app(config: dict) -> Flask:
    """Create and configure the Flask application."""
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent.parent / "templates"),
    )
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

    @app.route("/demo.csv")
    def demo_csv() -> Any:
        return send_file(Path(__file__).parent.parent / "static" / "demo.csv",
                         mimetype="text/csv", as_attachment=True, download_name="demo.csv")

    # ── JSON error handlers ───────────────────────────────────────────────
    # Flask/Werkzeug's default error pages are HTML. Every /api/* response
    # is expected to be JSON by the frontend — without these handlers, an
    # oversized or failed request returns an HTML page, the browser's
    # JSON.parse throws inside an event-handler callback with nothing to
    # catch it, and the upload promise never resolves *or* rejects. That's
    # what "hangs forever" actually was: not merely slow, but stuck.
    @app.errorhandler(413)
    def _too_large(_exc):
        return jsonify({
            "error": f"That batch is too large for one request (over "
                     f"{MAX_UPLOAD_MB} MB). Files upload in small chunks "
                     f"automatically — please try again."
        }), 413

    @app.errorhandler(500)
    def _server_error(exc):
        logger.exception("Unhandled server error: %s", exc)
        return jsonify({"error": "Server error — please try again."}), 500

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _cfg(key: str, default: Any = None) -> Any:
        return config.get(key, default)

    def _run_analysis(
        sheet_rows: list[dict],
        audio_dir: Path,
        recursive: bool,
        threshold: int,
        tolerance: float,
        use_microseconds: bool,
        sess: dict,
        dupe_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
        rounding: Optional[str] = None,
    ) -> dict:
        """Core analysis pipeline; updates *sess* and returns JSON payload."""
        audio_files = scan_audio_files(
            audio_dir    = audio_dir,
            recursive    = recursive,
            cache_db_name= _cfg("cache_db", ".duration_cache.db"),
        )
        for af in audio_files:
            if af["path"] in sess.get("local_tags", {}):
                af["title"], af["artist"] = sess["local_tags"][af["path"]]
        match_table, unmatched_audio = match_tracks(
            sheet_rows      = sheet_rows,
            audio_files     = audio_files,
            threshold       = threshold,
            tolerance       = tolerance,
            use_microseconds= use_microseconds,
            rounding        = rounding,
        )
        # Duplicate-download detection runs once against the freshly-scanned
        # audio_files (same song, two sites, two filename conventions). The
        # resulting path -> sibling-info map is stashed on the session and
        # reused by every later endpoint (reassign/unassign/rename/etc.) via
        # _serialise/_serialise_audio, so a flag raised here keeps showing up
        # no matter what the user does next — see the `rename` route for how
        # it's kept in sync when paths change.
        dup_groups = find_duplicate_groups(audio_files, threshold=dupe_threshold)
        dup_map = build_duplicate_map(dup_groups)

        sess["match_table"] = match_table
        sess["rounding"]    = rounding
        sess["audio_files"] = audio_files
        sess["audio_dir"]   = str(audio_dir)
        sess["dup_map"]     = dup_map
        return {
            "results":          _serialise(match_table, dup_map, sess.get("local_tags")),
            "unmatched_files":  _serialise_audio(unmatched_audio, dup_map, sess.get("local_tags")),
            "rename_formats":   list(RENAME_FORMATS.keys()),
            "duplicate_groups": dup_groups,
        }

    # ── Routes ───────────────────────────────────────────────────────────────

    @app.route("/")
    def index() -> Any:
        return render_template("index.html")

    @app.route("/static/sunset.jpg")
    def sunset_img() -> Any:
        return send_file(str(Path(__file__).parent.parent / "static" / "sunset.jpg"))

    @app.after_request
    def add_header(response: Any) -> Any:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    @app.route(f"{API}/health")
    def health() -> Any:
        return jsonify({"status": "ok", "active_sessions": _store.active_count})

    # ── Upload audio files ────────────────────────────────────────────────────

    @app.route(f"{API}/upload-audio", methods=["POST"])
    @_session
    def upload_audio(sess: dict) -> Any:
        """Save one chunk of an audio selection.

        The browser splits large selections into several small requests so
        one slow or failed chunk never means re-uploading everything (see
        the upload logic in templates/index.html). The FIRST chunk of a
        new selection is sent with reset=true, which clears out any
        previous upload owned by this session; every following chunk in
        the same selection appends into that same directory. The response
        always reports the running total on disk, so the client has an
        authoritative count even across many chunked requests.
        """
        files = request.files.getlist("audio_files")
        if not files or all(f.filename == "" for f in files):
            return jsonify({"error": "No audio files received."}), 400

        reset   = request.form.get("reset", "false").lower() == "true"
        tmp_dir = sess.get("_owned_audio_dir")
        if reset or not tmp_dir or not os.path.isdir(tmp_dir):
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)   # drop the old batch, don't leak it
            tmp_dir = tempfile.mkdtemp(prefix="sdm_audio_")

        saved  = 0
        errors: list[str] = []
        for f in files:
            safe_name = os.path.basename(f.filename.replace("\\", "/"))
            if not safe_name:
                continue
            safe_name = _safe_filename(safe_name)
            try:
                f.save(os.path.join(tmp_dir, safe_name))
                saved += 1
            except OSError as exc:
                # A single pathologically long or otherwise unsavable name
                # (e.g. still hitting a filesystem-specific limit) must not
                # fail the whole chunk — skip it and report it.
                logger.warning("Could not save uploaded file %r: %s", f.filename, exc)
                errors.append(f"Skipped (couldn't save): {f.filename}")

        sess["audio_dir"] = tmp_dir
        sess["_owned_audio_dir"] = tmp_dir   # safe to delete on eviction — we created it
        total = sum(
            1 for entry in os.scandir(tmp_dir)
            if entry.is_file() and os.path.splitext(entry.name)[1].lower() in AUDIO_EXTENSIONS
        )
        logger.info("Uploaded %d audio file(s) to %s (running total: %d)", saved, tmp_dir, total)
        resp = {"audio_dir": tmp_dir, "file_count": total, "chunk_file_count": saved}
        if errors:
            resp["errors"] = errors
        return jsonify(resp)

    # ── Local mode: register metadata only, audio stays on the user's PC ──

    @app.route(f"{API}/register-audio", methods=["POST"])
    @_session
    def register_audio(sess: dict) -> Any:
        files = (request.get_json(silent=True) or {}).get("files") or []
        if not files or len(files) > 5000:
            return jsonify({"error": "Select between 1 and 5000 audio files."}), 400
        if sess.get("_owned_audio_dir"):
            shutil.rmtree(sess["_owned_audio_dir"], ignore_errors=True)
        tmp = Path(tempfile.mkdtemp(prefix="sdm_local_")).resolve()
        tags = {}
        with DurationCache(tmp / _cfg("cache_db", ".duration_cache.db")) as cache:
            for i, item in enumerate(files):
                name = _safe_filename(os.path.basename(str(item.get("name", "")).replace("\\", "/")))
                if os.path.splitext(name)[1].lower() not in AUDIO_EXTENSIONS:
                    continue
                path, n = tmp / name, 2
                while path.exists():
                    path = tmp / f"{Path(name).stem} ({n}){Path(name).suffix}"
                    n += 1
                path.write_text(str(i))   # placeholder holding the browser's file index
                dur = item.get("duration")
                cache.set(path, float(dur) if isinstance(dur, (int, float)) else None,
                          str(item.get("album") or ""))
                tags[str(path)] = (str(item.get("title") or ""), str(item.get("artist") or ""))
        sess["audio_dir"] = sess["_owned_audio_dir"] = str(tmp)
        sess["local_tags"] = tags
        sess["local_dir"] = str(tmp)
        return jsonify({"audio_dir": str(tmp), "file_count": len(tags)})

    @app.route(f"{API}/local-manifest", methods=["GET"])
    @_session
    def local_manifest(sess: dict) -> Any:
        """Current (renamed) name of every matched file, keyed to the browser's index."""
        out = []
        for row in sess.get("match_table", []):
            path = Path(row.get("matched_file") or "")
            if str(path.parent) == sess.get("_owned_audio_dir") and path.is_file():
                out.append({"name": _display_name(str(path), sess.get("local_tags")), "index": int(path.read_text())})
        return jsonify({"files": out})

    # ── Analyse via CSV upload ─────────────────────────────────────────────────

    @app.route(f"{API}/analyse-csv", methods=["POST"])
    @_session
    def analyse_csv(sess: dict) -> Any:
        if "csv_file" not in request.files:
            return jsonify({"error": "No csv_file in request."}), 400
        csv_file = request.files["csv_file"]
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".csv", mode="wb")
        csv_file.save(tmp.name)

        audio_dir_str  = request.form.get("audio_dir", "").strip() or sess.get("audio_dir", "")
        recursive      = request.form.get("recursive", "true").lower() == "true"
        threshold      = int(request.form.get("threshold", _cfg("match_threshold", 55)))
        tolerance      = float(request.form.get("tolerance", _cfg("duration_tolerance_sec", 0.0)))
        use_microsec   = request.form.get("use_microseconds", "true").lower() == "true"
        rounding       = normalise_rounding(request.form.get("rounding", _cfg("duration_rounding", None)))
        dupe_threshold = float(request.form.get("dupe_threshold", _cfg("duplicate_threshold", DEFAULT_DUPLICATE_THRESHOLD)))

        if not audio_dir_str:
            return jsonify({"error": "Provide audio_dir or upload audio files first."}), 400
        audio_dir = Path(audio_dir_str)
        if not audio_dir.exists():
            return jsonify({"error": f"audio_dir does not exist: {audio_dir}"}), 400
        try:
            sheet_rows, _ = load_sheet(csv_path=tmp.name, sheet_id=None)
            # Keep a full column-for-column copy of the ORIGINAL file (every
            # column, not just the ones load_sheet extracts) so the "Updated
            # info csv" download can later reproduce it exactly, patching in
            # only the duration/diff/flag cells. Must happen before the temp
            # file is deleted in `finally` below.
            banner, header, raw_rows = read_raw_csv_template(tmp.name)
            sess["orig_csv_banner"] = banner
            sess["orig_csv_header"] = header
            sess["orig_csv_rows"]   = raw_rows
        except Exception as exc:
            return jsonify({"error": f"CSV parse failed: {exc}"}), 500
        finally:
            try: os.unlink(tmp.name)
            except OSError: pass
        if not sheet_rows:
            return jsonify({"error": "Sheet has no data rows."}), 400
        return jsonify(_run_analysis(sheet_rows, audio_dir, recursive,
                                     threshold, tolerance, use_microsec, sess, dupe_threshold, rounding))

    # ── Analyse via Sheet ID ──────────────────────────────────────────────────

    @app.route(f"{API}/analyse", methods=["POST"])
    @_session
    def analyse(sess: dict) -> Any:
        data           = request.get_json(force=True, silent=True) or {}
        sheet_id       = data.get("sheet_id", "").strip()
        audio_dir_str  = data.get("audio_dir", "").strip() or sess.get("audio_dir", "")
        recursive      = data.get("recursive", True)
        threshold      = int(data.get("threshold", _cfg("match_threshold", 55)))
        tolerance      = float(data.get("tolerance", _cfg("duration_tolerance_sec", 0.0)))
        use_microsec   = data.get("use_microseconds", True)
        rounding       = normalise_rounding(data.get("rounding", _cfg("duration_rounding", None)))
        dupe_threshold = float(data.get("dupe_threshold", _cfg("duplicate_threshold", DEFAULT_DUPLICATE_THRESHOLD)))
        creds_file     = _cfg("credentials_file", "creds.json")
        if not sheet_id:
            return jsonify({"error": "Provide sheet_id."}), 400
        if not audio_dir_str:
            return jsonify({"error": "Provide audio_dir or upload audio files first."}), 400
        audio_dir = Path(audio_dir_str)
        if not audio_dir.exists():
            return jsonify({"error": f"audio_dir does not exist: {audio_dir}"}), 400
        try:
            sheet_rows, gsheet_obj = load_sheet(csv_path=None, sheet_id=sheet_id, creds_file=creds_file)
            sess["gsheet_obj"] = gsheet_obj
        except Exception as exc:
            return jsonify({"error": f"Sheet load failed: {exc}"}), 500
        if not sheet_rows:
            return jsonify({"error": "Sheet has no data rows."}), 400
        # No original CSV exists in Sheet-ID mode, so the "Updated info csv"
        # download has nothing to template from. Explicitly clear any
        # left-over template from an earlier CSV-based analyse call in this
        # SAME session — otherwise a stale template could get served
        # against a completely different sheet's results.
        sess["orig_csv_banner"] = None
        sess["orig_csv_header"] = None
        sess["orig_csv_rows"]   = None
        return jsonify(_run_analysis(sheet_rows, audio_dir, recursive,
                                     threshold, tolerance, use_microsec, sess, dupe_threshold, rounding))

    # ── Reassign ──────────────────────────────────────────────────────────────

    @app.route(f"{API}/reassign", methods=["POST"])
    @_session
    def reassign(sess: dict) -> Any:
        data          = request.get_json(force=True, silent=True) or {}
        sheet_row     = data.get("sheet_row")
        new_file_path = data.get("file_path", "").strip()
        tolerance     = float(data.get("tolerance", _cfg("duration_tolerance_sec", 0.0)))
        use_microsec  = data.get("use_microseconds", True)
        rounding      = normalise_rounding(data.get("rounding", sess.get("rounding") or _cfg("duration_rounding", None)))
        sess["rounding"] = rounding
        if sheet_row is None or not new_file_path:
            return jsonify({"error": "sheet_row and file_path are required."}), 400
        new_path = Path(new_file_path)
        known = next((f for f in sess.get("audio_files", []) if f["path"] == str(new_path)), None)
        if known is None:
            return jsonify({"error": "File is not part of this analysis."}), 404

        match_table = sess.get("match_table", [])
        dur         = known["duration"] if str(new_path.parent) == sess.get("local_dir") else extract_duration(new_path)
        for row in match_table:
            if row["sheet_row"] == sheet_row:
                spotify_dur = row.get("spotify_dur")
                diff = round(dur - spotify_dur, 2) if (dur is not None and spotify_dur is not None) else None
                import math as _math
                if use_microsec:
                    flagged = abs(diff) > tolerance if diff is not None else False
                else:
                    flagged = abs(whole_second_diff(dur, spotify_dur, rounding)) > tolerance if (dur and spotify_dur) else False
                row.update({
                    "matched_file": str(new_path),
                    "file_dur":     dur,
                    "diff":         diff,
                    "flag_gt1s":    flagged,
                    "status":       "MANUAL",
                    "match_score":  0.0,
                })
                break
        sess["match_table"] = match_table

        audio_files = sess.get("audio_files", [])
        matched_paths = {r["matched_file"] for r in match_table if r.get("matched_file")}
        for af in audio_files:
            af["used"] = af["path"] in matched_paths
        sess["audio_files"] = audio_files

        unmatched_audio = [f for f in audio_files if not f.get("used")]
        unmatched_audio = compute_unmatched_status(unmatched_audio, match_table)

        return jsonify({
            "results":         _serialise(match_table, sess.get("dup_map", {}), sess.get("local_tags")),
            "unmatched_files": _serialise_audio(unmatched_audio, sess.get("dup_map", {}), sess.get("local_tags")),
        })

    # ── Unassign (deselect) a sheet row's matched file ──────────────────────────
    # Clears a row back to UNMATCHED so the file returns to the Extra Uploaded
    # list and the row returns to Not Uploaded. Same response shape as
    # reassign/assign-unmatched so the UI can re-render with renderResults().

    @app.route(f"{API}/unassign", methods=["POST"])
    @_session
    def unassign(sess: dict) -> Any:
        data      = request.get_json(force=True, silent=True) or {}
        sheet_row = data.get("sheet_row")
        if sheet_row is None:
            return jsonify({"error": "sheet_row is required."}), 400

        match_table = sess.get("match_table", [])
        found = False
        for row in match_table:
            if row["sheet_row"] == sheet_row:
                row.update({
                    "matched_file": None,
                    "file_dur":     None,
                    "diff":         None,
                    "flag_gt1s":    False,
                    "status":       "UNMATCHED",
                    "match_score":  0.0,
                })
                found = True
                break
        if not found:
            return jsonify({"error": f"Sheet row {sheet_row} not found."}), 404
        sess["match_table"] = match_table

        audio_files = sess.get("audio_files", [])
        matched_paths = {r["matched_file"] for r in match_table if r.get("matched_file")}
        for af in audio_files:
            af["used"] = af["path"] in matched_paths
        sess["audio_files"] = audio_files

        unmatched_audio = [f for f in audio_files if not f.get("used")]
        unmatched_audio = compute_unmatched_status(unmatched_audio, match_table)

        return jsonify({
            "results":         _serialise(match_table, sess.get("dup_map", {}), sess.get("local_tags")),
            "unmatched_files": _serialise_audio(unmatched_audio, sess.get("dup_map", {}), sess.get("local_tags")),
        })

    # ── Assign unmatched audio file to a sheet row ────────────────────────────

    @app.route(f"{API}/assign-unmatched", methods=["POST"])
    @_session
    def assign_unmatched(sess: dict) -> Any:
        data          = request.get_json(force=True, silent=True) or {}
        sheet_row     = data.get("sheet_row")
        file_path     = data.get("file_path", "").strip()
        tolerance     = float(data.get("tolerance", _cfg("duration_tolerance_sec", 0.0)))
        use_microsec  = data.get("use_microseconds", True)
        rounding      = normalise_rounding(data.get("rounding", sess.get("rounding") or _cfg("duration_rounding", None)))
        sess["rounding"] = rounding
        if sheet_row is None or not file_path:
            return jsonify({"error": "sheet_row and file_path are required."}), 400
        new_path = Path(file_path)
        known = next((f for f in sess.get("audio_files", []) if f["path"] == str(new_path)), None)
        if known is None:
            return jsonify({"error": "File is not part of this analysis."}), 404

        match_table  = sess.get("match_table", [])
        audio_files  = sess.get("audio_files", [])
        dur          = known["duration"] if str(new_path.parent) == sess.get("local_dir") else extract_duration(new_path)
        import math as _math

        for row in match_table:
            if row["sheet_row"] == sheet_row:
                spotify_dur = row.get("spotify_dur")
                diff = round(dur - spotify_dur, 2) if (dur is not None and spotify_dur is not None) else None
                if use_microsec:
                    flagged = abs(diff) > tolerance if diff is not None else False
                else:
                    flagged = abs(whole_second_diff(dur, spotify_dur, rounding)) > tolerance if (dur and spotify_dur) else False
                row.update({
                    "matched_file": str(new_path),
                    "file_dur":     dur,
                    "diff":         diff,
                    "flag_gt1s":    flagged,
                    "status":       "MANUAL",
                    "match_score":  0.0,
                })
                break

        sess["match_table"] = match_table

        matched_paths = {r["matched_file"] for r in match_table if r.get("matched_file")}
        for af in audio_files:
            af["used"] = af["path"] in matched_paths
        sess["audio_files"] = audio_files

        unmatched_audio = [f for f in audio_files if not f.get("used")]
        unmatched_audio = compute_unmatched_status(unmatched_audio, match_table)

        return jsonify({
            "results":         _serialise(match_table, sess.get("dup_map", {}), sess.get("local_tags")),
            "unmatched_files": _serialise_audio(unmatched_audio, sess.get("dup_map", {}), sess.get("local_tags")),
        })

    # ── Rename ────────────────────────────────────────────────────────────────

    @app.route(f"{API}/rename", methods=["POST"])
    @_session
    def rename(sess: dict) -> Any:
        data        = request.get_json(force=True, silent=True) or {}
        format_name = data.get("format_name", "")
        custom_tpl  = data.get("custom_template", "")
        template    = (
            custom_tpl
            or RENAME_FORMATS.get(format_name)
            or _cfg("rename_template", "{idx:03d} - {title} - {artist}{ext}")
        )
        match_table = sess.get("match_table", [])
        if not match_table:
            return jsonify({
                "results": [], "unmatched_files": [],
                "rename_stats": {"renamed": 0, "skipped_same_name": 0,
                                  "skipped_not_found": 0, "skipped_dest_exists": 0,
                                  "errors": []},
            })

        # Save mapping of old file paths by sheet_row to update audio_files after renaming
        old_matched_files = {r["sheet_row"]: r.get("matched_file") for r in match_table if r.get("matched_file")}

        match_table, stats = rename_matched_files(match_table, template=template)
        sess["match_table"] = match_table

        audio_files = sess.get("audio_files", [])
        old_to_new: dict[str, str] = {}
        for row in match_table:
            sheet_row = row.get("sheet_row")
            old_path = old_matched_files.get(sheet_row)
            new_path = row.get("matched_file")
            if old_path and new_path and old_path != new_path:
                old_to_new[old_path] = new_path
                for af in audio_files:
                    if af["path"] == old_path:
                        af["path"] = new_path
                        af["filename"] = os.path.basename(new_path)
                        break

        # dup_map is keyed by the paths files had at scan time — remap it so
        # lookups by the newly-renamed paths still resolve (see dedupe.remap_duplicate_map).
        if old_to_new:
            sess["dup_map"] = remap_duplicate_map(sess.get("dup_map", {}), old_to_new)

        matched_paths = {r["matched_file"] for r in match_table if r.get("matched_file")}
        for af in audio_files:
            af["used"] = af["path"] in matched_paths
        sess["audio_files"] = audio_files

        unmatched_audio = [f for f in audio_files if not f.get("used")]
        unmatched_audio = compute_unmatched_status(unmatched_audio, match_table)

        return jsonify({
            "results":         _serialise(match_table, sess.get("dup_map", {}), sess.get("local_tags")),
            "unmatched_files": _serialise_audio(unmatched_audio, sess.get("dup_map", {}), sess.get("local_tags")),
            "rename_stats":    stats,
        })

    # ── Download renamed files as a zip ───────────────────────────────────────

    @app.route(f"{API}/download-renamed-zip", methods=["GET"])
    @_session
    def download_renamed_zip(sess: dict) -> Any:
        """Stream a zip of every currently matched audio file for download.

        Filenames inside the zip reflect each file's CURRENT on-disk name —
        i.e. the renamed name if Rename has been run, or the original name
        otherwise. This is the primary way users get their files back when
        the audio was supplied via browser upload (and therefore lives in a
        server-side temp folder they cannot otherwise reach).
        """
        match_table = sess.get("match_table", [])
        zip_path = _build_renamed_zip(match_table)
        if zip_path is None:
            return jsonify({
                "error": "No matched audio files available. Run Analyse (and Rename) first."
            }), 400

        zip_dir = os.path.dirname(zip_path)

        @after_this_request
        def _cleanup(response):
            shutil.rmtree(zip_dir, ignore_errors=True)
            return response

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            zip_path,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"renamed_audio_{ts}.zip",
        )



    @app.route(f"{API}/candidates", methods=["POST"])
    @_session
    def candidates(sess: dict) -> Any:
        data      = request.get_json(force=True, silent=True) or {}
        sheet_row = data.get("sheet_row")
        top_n     = int(data.get("top_n", 5))
        match_table = sess.get("match_table", [])
        audio_dir   = Path(sess.get("audio_dir", "."))
        target = next((r for r in match_table if r["sheet_row"] == sheet_row), None)
        if target is None:
            return jsonify({"error": "Row not found."}), 404
        from .filename_parser import file_candidates
        from .matcher import combined_score
        import re as _re
        title  = target.get("track_title", "")
        artist = target.get("artist_name", "")
        scored = []
        for af in scan_audio_files(audio_dir=audio_dir, recursive=True):
            best = 0.0
            filename = Path(af["path"]).name
            m = _re.match(r"^(\d{1,3})[\.\s\-]+", filename)
            file_track_num = int(m.group(1)) if m else None
            for _, art_c, tit_c in file_candidates(af):
                score = combined_score(tit_c, art_c, title, artist)
                if file_track_num == sheet_row and score >= 30.0:
                    score = 100.0
                best = max(best, score)
            scored.append({"path": af["path"], "score": round(best, 1), "duration": af["duration"]})
        scored.sort(key=lambda x: x["score"], reverse=True)
        return jsonify({"candidates": scored[:top_n]})

    # ── Download report ───────────────────────────────────────────────────────

    @app.route(f"{API}/report", methods=["GET"])
    @_session
    def download_report(sess: dict) -> Any:
        match_table = sess.get("match_table", [])
        if not match_table:
            return jsonify({"error": "No results yet. Run Analyse first."}), 400
        dup_map = sess.get("dup_map", {})
        import csv
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for i, row in enumerate(match_table):
            writer.writerow(_row_to_csv_dict(row, i + 1, dup_map))
        output.seek(0)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            io.BytesIO(output.read().encode("utf-8")),
            mimetype="text/csv",
            as_attachment=True,
            download_name=f"duration_report_{ts}.csv",
        )

    # ── Missing / extra report ─────────────────────────────────────────────────
    # Two-section CSV: sheet rows never uploaded, and uploaded files never
    # matched to a sheet row. Same X-Session-Id + fetch()+Blob requirement as
    # every other session-scoped download (see downloadViaFetch in the UI).

    @app.route(f"{API}/report-missing", methods=["GET"])
    @_session
    def download_missing_report(sess: dict) -> Any:
        match_table = sess.get("match_table", [])
        if not match_table:
            return jsonify({"error": "No results yet. Run Analyse first."}), 400
        audio_files = sess.get("audio_files", [])

        # Re-sync 'used' from the CURRENT match_table before deriving
        # unmatched_audio — match_table may have changed since the initial
        # analyse (reassign, assign-unmatched, rename), and 'used' is never
        # set by the initial analyse pass itself, so it can't be trusted
        # on its own here.
        matched_paths = {r["matched_file"] for r in match_table if r.get("matched_file")}
        for af in audio_files:
            af["used"] = af["path"] in matched_paths
        sess["audio_files"] = audio_files

        unmatched_audio = [f for f in audio_files if not f.get("used")]
        unmatched_audio = compute_unmatched_status(unmatched_audio, match_table)

        output = io.StringIO()
        _write_missing_sections(output, match_table, unmatched_audio, sess.get("dup_map", {}))
        output.seek(0)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            io.BytesIO(output.read().encode("utf-8")),
            mimetype="text/csv",
            as_attachment=True,
            download_name=f"missing_extra_{ts}.csv",
        )

    # ── Updated info csv ─────────────────────────────────────────────────────
    # A drop-in replacement for the ORIGINALLY UPLOADED CSV: same banner, same
    # header row, same columns in the same order — including every column
    # this tool has no idea about — with only "track duration file",
    # "difference" and ">1s difference?" patched in place by column NAME.
    # Only available after a CSV-based analyse (not a Google Sheet ID), since
    # that's the only case with an original file to use as a template.

    @app.route(f"{API}/report-updated-info", methods=["GET"])
    @_session
    def download_updated_info_report(sess: dict) -> Any:
        match_table = sess.get("match_table", [])
        if not match_table:
            return jsonify({"error": "No results yet. Run Analyse first."}), 400
        header = sess.get("orig_csv_header")
        raw_rows = sess.get("orig_csv_rows")
        if not header or raw_rows is None:
            return jsonify({
                "error": "Updated info csv is only available after analysing via CSV upload "
                         "(not a Google Sheet ID) — there's no original file to use as a template."
            }), 400
        banner = sess.get("orig_csv_banner") or []

        data_rows = build_updated_info_rows(header, raw_rows, match_table, sess.get("rounding"))
        import csv
        output = io.StringIO()
        writer = csv.writer(output)
        if banner:
            writer.writerow(banner)
        writer.writerow(header)
        writer.writerows(data_rows)
        output.seek(0)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            io.BytesIO(output.read().encode("utf-8")),
            mimetype="text/csv",
            as_attachment=True,
            download_name=f"updated_info_{ts}.csv",
        )

    # ── Rename formats list ───────────────────────────────────────────────────

    @app.route(f"{API}/rename-formats", methods=["GET"])
    def rename_formats_list() -> Any:
        return jsonify({"formats": list(RENAME_FORMATS.keys())})

    return app


# ── Zip-building helper ──────────────────────────────────────────────────────

def _build_renamed_zip(match_table: list[dict]) -> Optional[str]:
    """Build a temporary zip archive of every currently matched audio file.

    Each entry uses the file's CURRENT on-disk filename, so the archive
    reflects any renaming already applied. Returns the path to the zip
    file, or None if there is nothing to zip.

    Uses ZIP_STORED (no compression) since audio formats are already
    compressed — re-compressing wastes CPU for no size benefit and keeps
    this fast even for large libraries under concurrent load.
    """
    candidates = [
        r for r in match_table
        if r.get("matched_file") and Path(r["matched_file"]).is_file()
    ]
    if not candidates:
        return None

    zip_dir  = tempfile.mkdtemp(prefix="sdm_dl_")
    zip_path = os.path.join(zip_dir, "renamed_audio.zip")
    used_names: set[str] = set()

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for row in candidates:
            src = Path(row["matched_file"])
            arcname = src.name
            if arcname in used_names:
                stem, suffix = src.stem, src.suffix
                n = 2
                while f"{stem} ({n}){suffix}" in used_names:
                    n += 1
                arcname = f"{stem} ({n}){suffix}"
            used_names.add(arcname)
            zf.write(src, arcname=arcname)

    return zip_path


def _display_name(path: str, tags: Optional[dict] = None) -> str:
    """Readable "Artist - Title.ext" for Windows short names; else the real name."""
    name = os.path.basename(path)
    title, artist = (tags or {}).get(path, ("", ""))
    if not (is_short_name(path) and title):
        return name
    label = f"{artist} - {title}" if artist else title
    label = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", label)
    return _safe_filename(label + os.path.splitext(name)[1].lower())


# ── Serialisation helpers ──────────────────────────────────────────────────

def _serialise(match_table: list[dict], dup_map: Optional[dict] = None, tags: Optional[dict] = None) -> list[dict]:
    import os
    dup_map = dup_map or {}
    out = []
    for r in match_table:
        dup_info = dup_map.get(r.get("matched_file"))
        out.append({
            "sheet_row":       r.get("sheet_row"),
            "track_title":     r.get("track_title", ""),
            "artist_name":     r.get("artist_name", ""),
            "album":           r.get("album", ""),
            "spotify_link":    r.get("spotify_link", ""),
            "spotify_dur":     r.get("spotify_dur"),
            "spotify_dur_raw": r.get("spotify_dur_raw", ""),
            "matched_file":    r.get("matched_file"),
            "matched_filename":_display_name(r["matched_file"], tags) if r.get("matched_file") else None,
            "file_dur":        r.get("file_dur"),
            # The matched file's own embedded album tag, so the UI can show
            # when it differs from the sheet's album (col C) — a cheap
            # sanity check even when both are short of the album_threshold
            # needed to actually influence match_score.
            "file_album":      r.get("file_album") or "",
            "album_mismatch":  bool(
                r.get("album") and r.get("file_album")
                and r["album"].strip().lower() != r["file_album"].strip().lower()
            ),
            "diff":            r.get("diff"),
            "flag_gt1s":       r.get("flag_gt1s", False),
            "match_score":     r.get("match_score", 0),
            # Which algorithm produced the match: a PATTERNS registry entry,
            # or "raw-filename-match" for the whole-filename fallback.
            "match_algorithm": r.get("match_pattern", ""),
            "status":          r.get("status", ""),
            "suggested_rename":r.get("suggested_rename", ""),
            # Duplicate-download flags — populated when this row's matched
            # file was grouped by dedupe.find_duplicate_groups() with one or
            # more other uploaded files believed to be the same song under a
            # different filename convention. None/[] when not part of a group.
            "dup_group_id":    dup_info["group_id"] if dup_info else None,
            "dup_score":       dup_info["score"] if dup_info else None,
            "dup_siblings":    [os.path.basename(p) for p in dup_info["siblings"]] if dup_info else [],
        })
    return out


def _serialise_audio(audio_files: list[dict], dup_map: Optional[dict] = None, tags: Optional[dict] = None) -> list[dict]:
    """Serialise unmatched audio files for the UI."""
    import os
    dup_map = dup_map or {}
    out = []
    for f in audio_files:
        dup_info = dup_map.get(f["path"])
        out.append({
            "path":     f["path"],
            "filename": _display_name(f["path"], tags),
            "duration": f.get("duration"),
            "album":    f.get("album") or "",
            "status":   f.get("status", "OK"),
            "best_match_score": f.get("best_match_score", 0.0),
            "match_status": f.get("match_status", "NOT_IN_CSV"),
            "dup_group_id": dup_info["group_id"] if dup_info else None,
            "dup_score":    dup_info["score"] if dup_info else None,
            "dup_siblings": [os.path.basename(p) for p in dup_info["siblings"]] if dup_info else [],
        })
    return out
