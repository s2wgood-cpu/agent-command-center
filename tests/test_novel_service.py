"""Tests for the fantasy-novel status loader and API endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.novel_service import load_novel_status
from backend.server import create_app


def test_load_novel_status_missing_dir(tmp_path: Path) -> None:
    res = load_novel_status(tmp_path / "nonexistent")
    assert res["ok"] is True
    assert res["available"] is False


def test_load_novel_status_reads_chapters_and_snapshot(tmp_path: Path) -> None:
    chapters_dir = tmp_path / "chapters_v4"
    chapters_dir.mkdir(parents=True)
    (chapters_dir / "1화_첫_출발.md").write_text("가나다라 마바사", encoding="utf-8")
    (chapters_dir / "2화_두_번째_밤.md").write_text("아자차카 타파하", encoding="utf-8")
    (chapters_dir / "story_summary_log_v4.md").write_text(
        "# 《테스트 소설 (가제)》 리빌드(v4) 회차별 요약\n\n"
        "## 현재 주인공 상태 스냅샷 (2화 종료 기준)\n"
        "- **위치**: **실트포드** 여관\n"
        "- **소지금**: 은화 32닢\n",
        encoding="utf-8",
    )

    res = load_novel_status(tmp_path)
    assert res["ok"] is True
    assert res["available"] is True
    assert res["title"] == "테스트 소설 (가제)"
    assert res["chapter_count"] == 2
    assert res["total_chars"] == 14
    assert res["latest_chapter"]["number"] == 2
    assert res["latest_chapter"]["title"] == "두 번째 밤"
    assert res["snapshot"]["위치"] == "실트포드 여관"
    assert res["snapshot"]["소지금"] == "은화 32닢"


def test_api_novel_status_endpoint(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NOVEL_PROJECT_DIR", str(tmp_path / "missing"))
    app = create_app()
    client = TestClient(app)
    resp = client.get("/api/novel/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["available"] is False
