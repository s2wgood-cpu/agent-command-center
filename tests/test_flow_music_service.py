"""Tests for the flow-music status loader and API endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.flow_music_service import load_flow_music_status
from backend.server import create_app


def test_load_flow_music_status_missing_dir(tmp_path: Path) -> None:
    res = load_flow_music_status(tmp_path / "nonexistent")
    assert res["ok"] is True
    assert res["available"] is False


def test_load_flow_music_status_counts_by_date_and_preset(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True)
    (out_dir / "20261206_001_city-pop_Midnight Glow.mp3").write_bytes(b"mp3")
    (out_dir / "20261206_002_focus_Tape Felt.mp3").write_bytes(b"mp3")
    (out_dir / "20261206_002_focus_Tape Felt.json").write_text("{}", encoding="utf-8")
    (out_dir / "20261207_001_focus_Morning Study.mp3").write_bytes(b"mp3")
    (out_dir / "20261208_001_sleep_Midnight Felt.mp3").write_bytes(b"mp3")
    (out_dir / "20261208_002_sleep_Ocean Mist.mp3").write_bytes(b"mp3")

    res = load_flow_music_status(tmp_path)
    assert res["ok"] is True
    assert res["available"] is True
    assert res["total_tracks"] == 5

    by_preset = {item["preset"]: item["count"] for item in res["by_preset"]}
    assert by_preset == {"focus": 2, "sleep": 2, "city-pop": 1}

    by_date = {item["date"]: item for item in res["by_date"]}
    assert by_date["2026-12-08"]["count"] == 2
    assert by_date["2026-12-07"]["count"] == 1
    assert by_date["2026-12-06"]["count"] == 2
    assert [d["date"] for d in res["by_date"]] == ["2026-12-08", "2026-12-07", "2026-12-06"]


def test_api_flow_music_status_endpoint(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FLOW_MUSIC_PROJECT_DIR", str(tmp_path / "missing"))
    app = create_app()
    client = TestClient(app)
    resp = client.get("/api/flow-music/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["available"] is False
