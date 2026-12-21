"""System.Media.Duration whole seconds: integer division of 100 ns ticks, fraction dropped."""
import inspect

import pytest

from src.durations import format_windows_mmss, to_ticks, whole_second_diff, windows_seconds
from src.matcher import match_tracks


def test_documented_example_122_099_seconds():
    assert to_ticks(122.099) == 1_220_990_000
    assert windows_seconds(122.099) == 122
    assert format_windows_mmss(122.099) == "2:02"      # Explorer: 00:02:02


@pytest.mark.parametrize("raw,expected", [
    (222.0, 222), (222.01, 222), (222.5, 222), (222.9999999, 222), (0.2, 0), (None, None),
])
def test_fraction_is_dropped_never_rounded(raw, expected):
    assert windows_seconds(raw) == expected


def test_float_noise_never_loses_a_second():
    assert windows_seconds(222.00000000000003) == 222
    assert windows_seconds(221.99999999999997) == 222   # is 2219999999.9999997 ticks -> nearest tick 2220000000


def test_format_mmss():
    assert format_windows_mmss(222.9) == "3:42"
    assert format_windows_mmss(60.0) == "1:00"
    assert format_windows_mmss(None) == ""


def test_whole_second_diff():
    assert whole_second_diff(222.9, 222.0) == 0
    assert whole_second_diff(222.0, 223.0) == -1
    assert whole_second_diff(None, 223.0) is None


def test_default_tolerance_is_zero():
    assert inspect.signature(match_tracks).parameters["tolerance"].default == 0.0
