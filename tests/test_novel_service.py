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


def test_load_novel_status_prefers_latest_version_v5(tmp_path: Path) -> None:
    v4_dir = tmp_path / "chapters_v4"
    v4_dir.mkdir(parents=True)
    (v4_dir / "1화_구버전.md").write_text("구버전", encoding="utf-8")

    v5_dir = tmp_path / "chapters_v5"
    v5_dir.mkdir(parents=True)
    (v5_dir / "제001화_닫힌_문_안쪽의_아침.md").write_text("첫째 화 본문", encoding="utf-8")
    (v5_dir / "제133화_마른_버드나무_고개의_역전술.md").write_text("최신 화 본문", encoding="utf-8")
    (v5_dir / "story_summary_log_v5.md").write_text(
        "# 《낮은 바다의 궁수 (가제)》 정식 마감본(v5.2) 1~133화 회차별 요약 & 상태 로그\n\n"
        "## 3. 현재 로안 상태 스냅샷 & 인벤토리 (`133화` 종료 기준)\n"
        "- **현재 위치**: **리버포드** 성문 앞\n"
        "- **동행**: **미레유(미라)**\n"
        "- **소지금**: 금화 24닢, 은화 79닢\n",
        encoding="utf-8",
    )
    (v5_dir / "writing_rules_v5.md").write_text("# 규칙\n", encoding="utf-8")

    worklog = tmp_path / "fantasy-novel.md"
    worklog.write_text(
        "# 작업 로그\n\n<!-- LOG_TOP -->\n\n"
        "### 2026-12-08 08:19 - 구버전 기록\n"
        "- 변경: 이전 기록\n",
        encoding="utf-8",
    )

    res = load_novel_status(tmp_path, worklog_path=worklog)
    assert res["ok"] is True
    assert res["available"] is True
    assert res["version"] == "v5.2"
    assert res["title"] == "낮은 바다의 궁수 (가제)"
    assert res["chapter_count"] == 2
    assert res["latest_chapter"]["number"] == 133
    assert res["latest_chapter"]["title"] == "마른 버드나무 고개의 역전술"
    assert res["snapshot_label"] == "133화 종료 기준"
    assert res["snapshot"]["위치"] == "리버포드 성문 앞"
    assert res["snapshot"]["동행"] == "미레유(미라)"
    assert res["snapshot"]["소지금"] == "금화 24닢, 은화 79닢"
    assert any(u["title"] == "집필 규칙 수정" for u in res["recent_updates"])


def test_api_novel_status_endpoint(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NOVEL_PROJECT_DIR", str(tmp_path / "missing"))
    app = create_app()
    client = TestClient(app)
    resp = client.get("/api/novel/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["available"] is False
