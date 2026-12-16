from src import audio_scanner
from src.dedupe import find_duplicate_groups
from src.filename_parser import is_short_name
from src.matcher import match_tracks

ROW = {"sheet_row": 3, "track_title": "Moonlight Sonata", "artist_name": "Ludwig van Beethoven",
       "album": "", "spotify_dur": 180.0}


def _file(name, **extra):
    return {"path": f"/x/{name}", "duration": 180.0, "status": "OK", "album": "", **extra}


def test_detects_short_names():
    assert is_short_name("JO1DBF~1.MP3") and is_short_name("LUDWIG~4.MP3")
    assert not is_short_name("Artist - Song~1.mp3")


def test_short_name_matches_on_tags():
    f = _file("LUDWIG~4.MP3", title="Moonlight Sonata", artist="Ludwig van Beethoven")
    table, _ = match_tracks([ROW], [f])
    assert table[0]["matched_file"] == f["path"]


def test_short_name_without_tags_is_flagged_not_guessed():
    files = [_file("LUDWIG~3.MP3"), _file("LUDWIG~4.MP3")]
    table, extra = match_tracks([ROW], files)
    assert table[0]["matched_file"] is None
    assert {f["match_status"] for f in extra} == {"SHORT_NAME"}
    assert find_duplicate_groups(files) == []


def test_scanner_reads_tags_for_short_names(tmp_path, monkeypatch):
    (tmp_path / "LUDWIG~4.MP3").write_bytes(b"x")
    monkeypatch.setattr(audio_scanner, "extract_title_artist", lambda p: ("T", "A"))
    out = audio_scanner.scan_audio_files(tmp_path)
    assert (out[0]["title"], out[0]["artist"]) == ("T", "A")


def test_different_lengths_are_not_duplicates():
    a = _file("Bach - Partita No. 6 VI.mp3")
    b = _file("Bach - Partita No. 6 VII.mp3")
    b["duration"] = 220.0
    assert find_duplicate_groups([a, b]) == []


def test_short_name_displayed_from_tags():
    from src.web_server import _display_name
    tags = {"/x/JO1DBF~1.MP3": ("Gigue: VII", "Bach")}
    assert _display_name("/x/JO1DBF~1.MP3", tags) == "Bach - Gigue_ VII.mp3"


def test_numbered_copy_of_a_short_name_is_still_short():
    assert is_short_name("JOHANN~3 (2).MP3")
    from src.web_server import _display_name
    assert _display_name("/x/JOHANN~3 (2).MP3", {"/x/JOHANN~3 (2).MP3": ("Air", "Bach")}) == "Bach - Air.mp3"
