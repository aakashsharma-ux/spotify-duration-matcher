"""File length the way Windows reports it: ``System.Media.Duration``.

Explorer's *Length* comes from the ``System.Media.Duration`` property
(``PKEY_Media_Duration``), a count of 100-nanosecond ticks that the file
type's property handler works out from header/container math only — it never
decodes audio.  This module gives that same number two ways:

1. **On Windows** the real property is read from the shell property store
   (needs ``pywin32``; skipped silently if it isn't installed).
2. **Anywhere else** (Linux/macOS/Render) the property handler's arithmetic is
   reproduced for the formats where it differs from a generic reader:

   * WAV      data-chunk bytes / byte rate (``fmt `` chunk)
   * MP3      Xing / Info / VBRI frame count when present; otherwise the
              first frame's bitrate against the audio byte size (so a VBR
              file with no Xing header is mis-measured exactly like Windows
              mis-measures it)
   * others   (FLAC, M4A, ...) total samples / sample rate, which is what the
              container header holds — mutagen reads the same fields

``windows_duration_seconds`` returns seconds as a float (tick precision kept)
or ``None`` when Windows would show no Length for the file.
"""

from __future__ import annotations

import logging
import struct
import sys
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

from .durations import TICKS_PER_SECOND

# ── MP3 tables ────────────────────────────────────────────────────────────────
_BITRATES = {
    # (mpeg1?, layer) -> kbps by bitrate index 1..14
    (True, 1):  [32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (True, 2):  [32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (True, 3):  [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (False, 1): [32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (False, 2): [8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (False, 3): [8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_SAMPLE_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _parse_frame_header(b: bytes) -> Optional[dict]:
    """Decode a 4-byte MPEG audio frame header, or None if it isn't valid."""
    if len(b) < 4 or b[0] != 0xFF or (b[1] & 0xE0) != 0xE0:
        return None
    version = (b[1] >> 3) & 3          # 3=MPEG1, 2=MPEG2, 0=MPEG2.5, 1=reserved
    layer = 4 - ((b[1] >> 1) & 3)       # 1..3 (0 would be reserved)
    br_idx = (b[2] >> 4) & 0xF
    sr_idx = (b[2] >> 2) & 3
    if version == 1 or layer == 4 or br_idx in (0, 15) or sr_idx == 3:
        return None
    mpeg1 = version == 3
    bitrate = _BITRATES[(mpeg1, layer)][br_idx - 1] * 1000
    sample_rate = _SAMPLE_RATES[version][sr_idx]
    padding = (b[2] >> 1) & 1
    mono = ((b[3] >> 6) & 3) == 3
    if layer == 1:
        spf = 384
        frame_len = (12 * bitrate // sample_rate + padding) * 4
    else:
        spf = 1152 if (layer == 2 or mpeg1) else 576
        coef = 144 if (layer == 2 or mpeg1) else 72
        frame_len = coef * bitrate // sample_rate + padding
    return {
        "mpeg1": mpeg1, "layer": layer, "bitrate": bitrate, "sample_rate": sample_rate,
        "spf": spf, "frame_len": frame_len, "mono": mono, "crc": not (b[1] & 1),
    }


def _mp3_seconds(path: Path) -> Optional[float]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        head = fh.read(10)
        start = 0
        if head[:3] == b"ID3" and len(head) == 10:
            tag = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
            start = 10 + tag + (10 if head[5] & 0x10 else 0)
        # Find the first frame whose successor is also a valid frame.
        fh.seek(start)
        buf = fh.read(256 * 1024)
        pos = 0
        frame = None
        while True:
            pos = buf.find(b"\xff", pos)
            if pos < 0 or pos + 4 > len(buf):
                return None
            hdr = _parse_frame_header(buf[pos:pos + 4])
            if hdr and hdr["frame_len"] > 4:
                nxt = pos + hdr["frame_len"]
                if nxt + 4 > len(buf) or _parse_frame_header(buf[nxt:nxt + 4]):
                    frame = hdr
                    break
            pos += 1
        frame_start = start + pos

        # VBR/CBR info header lives after the (optional CRC +) side info.
        side = (17 if frame["mono"] else 32) if frame["mpeg1"] else (9 if frame["mono"] else 17)
        tag_at = pos + 4 + (2 if frame["crc"] else 0) + side
        if buf[tag_at:tag_at + 4] in (b"Xing", b"Info"):
            flags = struct.unpack(">I", buf[tag_at + 4:tag_at + 8])[0]
            if flags & 1:
                frames = struct.unpack(">I", buf[tag_at + 8:tag_at + 12])[0]
                if frames > 0:
                    return frames * frame["spf"] / frame["sample_rate"]
        vbri_at = pos + 4 + 32
        if buf[vbri_at:vbri_at + 4] == b"VBRI":
            frames = struct.unpack(">I", buf[vbri_at + 14:vbri_at + 18])[0]
            if frames > 0:
                return frames * frame["spf"] / frame["sample_rate"]

        # No header: estimate from the first frame's bitrate and the audio size.
        audio_bytes = size - frame_start
        fh.seek(max(size - 128, 0))
        if size >= 128 and fh.read(3) == b"TAG":
            audio_bytes -= 128
        if audio_bytes <= 0:
            return None
        return audio_bytes * 8 / frame["bitrate"]


def _wav_seconds(path: Path) -> Optional[float]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        riff = fh.read(12)
        if len(riff) < 12 or riff[:4] not in (b"RIFF", b"RF64") or riff[8:12] != b"WAVE":
            return None
        byte_rate = None
        while True:
            hdr = fh.read(8)
            if len(hdr) < 8:
                return None
            cid, clen = hdr[:4], struct.unpack("<I", hdr[4:])[0]
            if cid == b"fmt ":
                data = fh.read(min(clen, 16))
                if len(data) < 12:
                    return None
                byte_rate = struct.unpack("<I", data[8:12])[0]
                fh.seek(clen - len(data) + (clen & 1), 1)
            elif cid == b"data":
                if clen in (0, 0xFFFFFFFF) or fh.tell() + clen > size:
                    clen = size - fh.tell()      # streamed / truncated file
                return clen / byte_rate if byte_rate else None
            else:
                fh.seek(clen + (clen & 1), 1)


def _native_windows_seconds(path: Path) -> Optional[float]:
    """Read System.Media.Duration from the shell property store (Windows only)."""
    if sys.platform != "win32":
        return None
    try:
        from win32com.propsys import propsys, pscon  # type: ignore
    except ImportError:
        return None
    try:
        store = propsys.SHGetPropertyStoreFromParsingName(str(path))
        ticks = store.GetValue(pscon.PKEY_Media_Duration).GetValue()
        return round(int(ticks) / TICKS_PER_SECOND, 7) if ticks else None
    except Exception as exc:  # noqa: BLE001 — no handler for this file type
        logger.debug("System.Media.Duration unavailable for %s: %s", path.name, exc)
        return None


def windows_duration_seconds(path: Path) -> Optional[float]:
    """``System.Media.Duration`` of *path* in seconds, or None if not available."""
    native = _native_windows_seconds(path)
    if native is not None:
        return native
    try:
        ext = path.suffix.lower()
        if ext == ".mp3":
            secs = _mp3_seconds(path)
        elif ext == ".wav":
            secs = _wav_seconds(path)
        else:
            return None
    except (OSError, struct.error, ZeroDivisionError) as exc:
        logger.debug("Windows-style duration failed for %s: %s", path.name, exc)
        return None
    if secs is None:
        return None
    # Windows keeps whole 100 ns ticks (nearest tick: float noise must not cost one).
    return round(secs * TICKS_PER_SECOND) / TICKS_PER_SECOND
