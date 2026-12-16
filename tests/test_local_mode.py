import io

from src.web_server import create_app


def test_local_mode_analyse_rename_manifest():
    c = create_app({}).test_client()
    h = {"X-Session-Id": "local"}
    r = c.post("/api/register-audio", headers=h, json={"files": [
        {"name": "LUDWIG~4.MP3", "duration": 180.0, "title": "Song", "artist": "A"}]})
    assert r.json["file_count"] == 1
    sheet = "b\nh\nSong,A" + "," * 13 + "3:00\n"
    r = c.post("/api/analyse-csv", headers=h, data={"csv_file": (io.BytesIO(sheet.encode()), "s.csv")})
    row = r.json["results"][0]
    assert row["file_dur"] == 180.0
    c.post("/api/rename", headers=h, json={"format_name": "Title - Artist"})
    files = c.get("/api/local-manifest", headers=h).json["files"]
    assert files[0]["index"] == 0 and files[0]["name"].startswith("Song - A")
    r = c.post("/api/reassign", headers=h, json={"sheet_row": row["sheet_row"], "file_path": __file__})
    assert r.status_code == 404
