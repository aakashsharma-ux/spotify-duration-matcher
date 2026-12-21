"""Windows-style whole-second durations and the default tolerance of 0."""
import inspect

import pytest

from src.durations import (
    DEFAULT_ROUNDING, format_windows_mmss, normalise_rounding, whole_second_diff, windows_seconds,
)
from src.matcher import match_tracks


@pytest.mark.parametrize("raw,mode,expected", [
    (222.0, "floor", 222), (222.99, "floor", 222), (222.4, None, 222),
    (222.4, "round", 222), (222.5, "round", 223), (222.99, "round", 223),
    (222.0, "ceil", 222), (222.01, "ceil", 223), (0.2, "ceil", 1),
    (None, "floor", None),
])
def test_windows_seconds_modes(raw, mode, expected):
    assert windows_seconds(raw, mode) == expected


def test_default_rounding_is_floor():
    assert DEFAULT_ROUNDING == "floor"
    assert normalise_rounding(None) == "floor"
    assert normalise_rounding("bogus") == "floor"
    assert normalise_rounding("CEIL") == "ceil"


@pytest.mark.parametrize("mode", ["floor", "round", "ceil"])
def test_float_noise_never_adds_a_second(mode):
    assert windows_seconds(222.00000000000003, mode) == 222


def test_format_mmss():
    assert format_windows_mmss(222.9) == "3:42"
    assert format_windows_mmss(222.9, "ceil") == "3:43"
    assert format_windows_mmss(60.0) == "1:00"
    assert format_windows_mmss(None) == ""


def test_whole_second_diff():
    assert whole_second_diff(222.9, 222.0) == 0
    assert whole_second_diff(222.9, 222.0, "ceil") == 1
    assert whole_second_diff(None, 223.0) is None


def test_default_tolerance_is_zero():
    assert inspect.signature(match_tracks).parameters["tolerance"].default == 0.0
