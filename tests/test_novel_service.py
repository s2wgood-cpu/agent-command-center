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


def test_load_novel_status_reads_recent_updates_from_worklog(tmp_path: Path) -> None:
    novel_dir = tmp_path / "novel"
    (novel_dir / "chapters_v4").mkdir(parents=True)
    (novel_dir / "chapters_v4" / "1화_시작.md").write_text("본문", encoding="utf-8")

    worklog = tmp_path / "fantasy-novel.md"
    worklog.write_text(
        "# 작업 로그\n\n<!-- LOG_TOP -->\n\n"
        "### 2026-12-08 08:19 - 10화 리아 복장 대사 수정\n"
        "- 변경: 브란 대사로 이동\n\n"
        "### 2026-12-07 21:50 - 히로인 6인 특징 반영\n"
        "- 변경: 시그니처 특징 기록\n",
        encoding="utf-8",
    )

    res = load_novel_status(novel_dir, worklog_path=worklog)
    assert len(res["recent_updates"]) == 2
    assert res["recent_updates"][0]["date"] == "12-08"
    assert res["recent_updates"][0]["title"] == "10화 리아 복장 대사 수정"
    assert res["recent_updates"][0]["summary"] == "브란 대사로 이동"


def test_load_novel_status_merges_newer_local_setting_files(tmp_path: Path) -> None:
    import os
    import time

    novel_dir = tmp_path / "novel"
    chapters_dir = novel_dir / "chapters_v4"
    chapters_dir.mkdir(parents=True)
    (chapters_dir / "1화_시작.md").write_text("본문", encoding="utf-8")

    worklog = tmp_path / "fantasy-novel.md"
    worklog.write_text(
        "# 작업 로그\n\n<!-- LOG_TOP -->\n\n"
        "### 2026-12-08 08:19 - 10화 리아 복장 대사 수정\n"
        "- 변경: 브란 대사로 이동\n",
        encoding="utf-8",
    )

    plan = chapters_dir / "story_plan_v4.md"
    plan.write_text("# 기획안\n", encoding="utf-8")
    now = time.time()
    os.utime(plan, (now, now))

    res = load_novel_status(novel_dir, worklog_path=worklog)
    assert len(res["recent_updates"]) >= 2
    assert res["recent_updates"][0]["title"] == "집필 기획안 수정"
    assert "story_plan_v4.md" in res["recent_updates"][0]["summary"]
    assert res["recent_updates"][1]["title"] == "10화 리아 복장 대사 수정"


def test_api_novel_status_endpoint(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NOVEL_PROJECT_DIR", str(tmp_path / "missing"))
    app = create_app()
    client = TestClient(app)
    resp = client.get("/api/novel/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["available"] is False
