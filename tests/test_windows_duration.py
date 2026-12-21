"""System.Media.Duration emulation: header math the Windows property handler uses."""
import struct
import wave

import pytest

from src.audio_scanner import extract_duration
from src.windows_duration import windows_duration_seconds

# MPEG1 Layer III, 128 kbps, 44.1 kHz, no padding, stereo -> 417-byte frames
FRAME_HDR = bytes([0xFF, 0xFB, 0x90, 0x00])
FRAME_LEN = 417


def _frames(n, xing_frames=None):
    out = bytearray()
    for i in range(n):
        f = bytearray(FRAME_HDR + bytes(FRAME_LEN - 4))
        if i == 0 and xing_frames is not None:
            f[4 + 32:4 + 32 + 4] = b"Xing"
            f[4 + 32 + 4:4 + 32 + 8] = struct.pack(">I", 1)
            f[4 + 32 + 8:4 + 32 + 12] = struct.pack(">I", xing_frames)
        out += f
    return bytes(out)


def test_mp3_without_info_header_uses_bitrate_and_size(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(_frames(1000))
    assert windows_duration_seconds(p) == pytest.approx(1000 * FRAME_LEN * 8 / 128000, abs=1e-4)


def test_mp3_xing_frame_count_wins_over_size(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(_frames(1000, xing_frames=500))   # header claims fewer frames than the bytes hold
    assert windows_duration_seconds(p) == pytest.approx(500 * 1152 / 44100, abs=1e-4)


def test_mp3_skips_id3v2_tag(tmp_path):
    body = _frames(100)
    tag = b"ID3\x03\x00\x00" + bytes([0, 0, 0x02, 0x00]) + bytes(256)   # syncsafe size 256
    p = tmp_path / "a.mp3"
    p.write_bytes(tag + body)
    assert windows_duration_seconds(p) == pytest.approx(100 * FRAME_LEN * 8 / 128000, abs=1e-4)


def test_wav_uses_data_chunk_over_byte_rate(tmp_path):
    p = tmp_path / "a.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
        w.writeframes(bytes(44100 * 4 * 3 + 4 * 22050))   # 3.5 s
    assert windows_duration_seconds(p) == pytest.approx(3.5, abs=1e-6)


def test_unsupported_or_garbage_returns_none(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(b"not audio at all" * 10)
    assert windows_duration_seconds(p) is None
    q = tmp_path / "a.flac"
    q.write_bytes(b"x")
    assert windows_duration_seconds(q) is None


def test_extract_duration_prefers_windows_value(tmp_path):
    p = tmp_path / "a.mp3"
    p.write_bytes(_frames(1000))
    assert extract_duration(p) == pytest.approx(1000 * FRAME_LEN * 8 / 128000, abs=1e-4)
