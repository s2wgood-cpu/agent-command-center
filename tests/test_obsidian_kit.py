from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
KIT_DIR = REPO_ROOT / "obsidian-kit"
APPEND_BIN = KIT_DIR / "scripts" / "obsidian-log-append"
GUARD_BIN = KIT_DIR / "scripts" / "obsidian-guard.py"
AUDITOR_BIN = KIT_DIR / "scripts" / "vault_auditor.py"
TEMPLATE_DIR = KIT_DIR / "vault-template"


def _copy_template_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    shutil.copytree(TEMPLATE_DIR, vault)
    return vault


def test_starter_template_is_100_percent_healthy() -> None:
    res = subprocess.run(
        [sys.executable, str(AUDITOR_BIN), "--vault", str(TEMPLATE_DIR)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "100% HEALTHY" in res.stdout


def test_append_state_add_guard_autorotate_and_demote(tmp_path: Path) -> None:
    vault = _copy_template_vault(tmp_path)

    # 1) Reject oversized pure text (>1200 chars)
    too_long = "가" * 1205
    bad = subprocess.run(
        [
            sys.executable,
            str(APPEND_BIN),
            "--vault", str(vault),
            "-m", "샘플",
            "-t", "과대 본문 거부 테스트",
            "--host", "TestHost",
            "--account", "tester",
            "-b", too_long,
        ],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2

    # 2) Allow long Markdown link / URL because pure-char counter excludes links
    long_url = "https://example.com/" + ("a" * 1300)
    ok_url = subprocess.run(
        [
            sys.executable,
            str(APPEND_BIN),
            "--vault", str(vault),
            "-m", "샘플",
            "-t", "URL 제외 글자수 테스트",
            "--ts", "2026-12-04 01:00",
            "--host", "TestHost",
            "--account", "tester",
            "--state-add", "- **환경**: `Portable v1.0`",
            "-b", f"- 변경: [긴 링크]({long_url}) 첨부\n- 검증: 통과",
        ],
        capture_output=True,
        text=True,
    )
    assert ok_url.returncode == 0, ok_url.stderr

    master = vault / "작업-로그" / "프로젝트" / "샘플_프로젝트.md"
    txt = master.read_text(encoding="utf-8")
    # Preserved sibling bullet ('저장 규칙') while updating '환경'
    assert "**환경**: `Portable v1.0`" in txt
    assert "**저장 규칙**:" in txt

    # 3) Append 8 more entries to trigger Auto-Rotate (>8 total entries)
    for i in range(2, 10):
        r = subprocess.run(
            [
                sys.executable,
                str(APPEND_BIN),
                "--vault", str(vault),
                "-m", "샘플",
                "-t", f"회차 {i}",
                "--ts", f"2026-12-04 0{i}:00",
                "--host", "TestHost",
                "--account", "tester",
                "-b", f"- 변경: 테스트 회차 {i}\n- 검증: OK",
            ],
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stderr

    arch = vault / "작업-로그" / "아카이브" / "샘플_프로젝트_이전기록.md"
    assert arch.exists()
    arch_txt = arch.read_text(encoding="utf-8")
    assert "초기 작업 로그 템플릿 생성" in arch_txt

    # 4) --demote immediately moves a matching entry to archive
    dem = subprocess.run(
        [
            sys.executable,
            str(APPEND_BIN),
            "--vault", str(vault),
            "-m", "샘플",
            "-t", "최종 확정본",
            "--ts", "2026-12-04 23:00",
            "--host", "TestHost",
            "--account", "tester",
            "--demote", "URL 제외 글자수 테스트",
            "-b", "- 변경: 이전 테스트 회차 치우기\n- 검증: OK",
        ],
        capture_output=True,
        text=True,
    )
    assert dem.returncode == 0, dem.stderr
    assert "URL 제외 글자수 테스트" not in master.read_text(encoding="utf-8")
    assert "URL 제외 글자수 테스트" in arch.read_text(encoding="utf-8")

    # 5) Auditor reports 100% HEALTHY after rotations & demotes
    aud = subprocess.run(
        [sys.executable, str(AUDITOR_BIN), "--vault", str(vault)],
        capture_output=True,
        text=True,
    )
    assert aud.returncode == 0, aud.stdout + aud.stderr
    assert "100% HEALTHY" in aud.stdout


def test_obsidian_guard_hook_rules(tmp_path: Path) -> None:
    vault = _copy_template_vault(tmp_path)
    base_env = {**os.environ, "OBSIDIAN_VAULT_DIR": str(vault)}
    base_env.pop("AGY_DISPATCH_LEASE_ID", None)

    def run_hook(payload: dict, extra_env: dict | None = None) -> dict:
        env = {**base_env, **(extra_env or {})}
        res = subprocess.run(
            [sys.executable, str(GUARD_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0
        return json.loads(res.stdout)

    # Deny worker write
    d1 = run_hook(
        {"tool_name": "Write", "tool_input": {"file_path": str(vault / "note.md"), "content": "hi"}},
        {"AGY_DISPATCH_LEASE_ID": "lease-123"},
    )
    assert d1["decision"] == "deny"

    # Deny fragmented date file in 작업-로그/프로젝트/
    d2 = run_hook(
        {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(vault / "작업-로그" / "프로젝트" / "2026-12-04_frag.md"),
                "content": "hello",
            },
        }
    )
    assert d2["decision"] == "deny"

    # Deny inline [이전 설정] in active worklog
    d3 = run_hook(
        {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(vault / "작업-로그" / "프로젝트" / "샘플_프로젝트.md"),
                "new_string": "### `[이전 설정]` old stuff",
            },
        }
    )
    assert d3["decision"] == "deny"

    # Allow clean edit to project master
    a1 = run_hook(
        {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(vault / "작업-로그" / "프로젝트" / "샘플_프로젝트.md"),
                "new_string": "- **상태**: 정상",
            },
        }
    )
    assert a1["decision"] == "allow"
