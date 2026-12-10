from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from backend import cockpit_service
from backend.server import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_portable_app_bootstrap_and_removed_personal_routes(tmp_path: Path, monkeypatch) -> None:
    ws_dir = tmp_path / "workspace"
    vault_dir = tmp_path / "vault"
    ws_dir.mkdir()
    vault_dir.mkdir()

    monkeypatch.setenv("ACC_WORKSPACE_DIR", str(ws_dir))
    monkeypatch.setenv("OBSIDIAN_VAULT_DIR", str(vault_dir))
    monkeypatch.setattr(cockpit_service, "COCKPIT_DATA_DIR", tmp_path / "missing_cockpit")
    monkeypatch.setattr(cockpit_service, "FLOW_SNAPSHOT_PATH", tmp_path / "missing_flow.json")
    monkeypatch.setattr(cockpit_service, "FLOW_MUSIC_SNAPSHOT_PATH", tmp_path / "missing_music.json")

    (tmp_path / "frontend").symlink_to(REPO_ROOT / "frontend")

    app = create_app(
        base_dir=tmp_path,
        config_path=tmp_path / "config" / "agents.json",
        db_path=tmp_path / "data" / "hub.db",
        enable_watcher=False,
    )

    with TestClient(app) as client:
        idx = client.get("/")
        assert idx.status_code == 200
        assert "Agent Command Center" in idx.text

        mf = client.get("/manifest.webmanifest")
        assert mf.status_code == 200

        boot = client.get("/api/bootstrap")
        assert boot.status_code == 200
        payload = boot.json()
        assert "settings" in payload
        assert "shared_git_repo" in payload["settings"]
        assert isinstance(payload["agents"], list)
        assert isinstance(payload["herdr_panes"], list)

        roots = client.get("/api/files/roots")
        assert roots.status_code == 200
        root_paths = {r["key"]: Path(r["path"]) for r in roots.json()["roots"]}
        assert root_paths["workspace"] == ws_dir.resolve()
        assert root_paths["obsidian"] == vault_dir.resolve()

        ck = client.get("/api/cockpit/state")
        assert ck.status_code == 200
        assert ck.json()["accounts"] == []

        route_paths = {getattr(r, "path", "") for r in app.routes}
        cockpit_routes = {p for p in route_paths if p.startswith("/api/cockpit")}
        assert cockpit_routes == {"/api/cockpit/state"}
        assert "/api/agents/{agent_id}/sync-web" in route_paths
        assert "/api/rooms" in route_paths


def test_frontend_js_syntax() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node is required to check frontend/app.js syntax"
    res = subprocess.run(
        [node_bin, "--check", str(REPO_ROOT / "frontend" / "app.js")],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr


def test_transcript_usage_thresholds(tmp_path: Path, monkeypatch) -> None:
    import json
    from backend import agy_runner

    sid = "conv-test-123"
    logs_dir = tmp_path / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact = logs_dir / "transcript.jsonl"
    full = logs_dir / "transcript_full.jsonl"

    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_TURNS", 3)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_STEPS", 10)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_KB", 10.0)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_TURNS", 5)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_STEPS", 20)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_KB", 20.0)
    agy_runner._TRANSCRIPT_USAGE_CACHE.clear()

    def write_steps(user_turns: int, extra_steps: int) -> None:
        lines = [json.dumps({"type": "USER_INPUT", "content": f"q{i}"}) for i in range(user_turns)]
        lines.extend(json.dumps({"type": "PLANNER_RESPONSE", "content": f"a{i}"}) for i in range(extra_steps))
        text = "\n".join(lines) + "\n"
        compact.write_text(text, encoding="utf-8")
        full.write_text(text, encoding="utf-8")

    write_steps(2, 2)
    u_ok = agy_runner.get_transcript_usage(sid, brain_dir=tmp_path)
    assert u_ok is not None
    assert u_ok["user_turns"] == 2
    assert u_ok["steps"] == 4
    assert u_ok["level"] == "ok"
    assert u_ok["recommended_action"] == ""

    write_steps(3, 2)
    u_warn = agy_runner.get_transcript_usage(sid, brain_dir=tmp_path)
    assert u_warn is not None
    assert u_warn["level"] == "warn"
    assert u_warn["recommended_action"] == "compact"

    write_steps(5, 2)
    u_crit = agy_runner.get_transcript_usage(sid, brain_dir=tmp_path)
    assert u_crit is not None
    assert u_crit["level"] == "critical"
    assert u_crit["recommended_action"] == "new"
    assert u_crit["pct"] == 100


def test_transcript_usage_reset_and_compact_baseline(tmp_path: Path, monkeypatch) -> None:
    import json
    from backend import agy_runner

    sid = "conv-reset-456"
    logs_dir = tmp_path / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact = logs_dir / "transcript.jsonl"
    full = logs_dir / "transcript_full.jsonl"

    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_TURNS", 3)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_STEPS", 10)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_KB", 10.0)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_TURNS", 5)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_STEPS", 20)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_KB", 20.0)
    agy_runner._TRANSCRIPT_USAGE_CACHE.clear()
    agy_runner._PANE_COMPACT_BASELINE.clear()
    agy_runner._PANE_RESET_SESSION.clear()

    lines = [json.dumps({"type": "USER_INPUT", "content": f"q{i}"}) for i in range(5)]
    text = "\n".join(lines) + "\n"
    compact.write_text(text, encoding="utf-8")
    full.write_text(text, encoding="utf-8")

    agy_runner.mark_pane_compacted("pane-1", sid, brain_dir=tmp_path)
    comp_base = agy_runner._PANE_COMPACT_BASELINE.get("pane-1")
    assert comp_base is not None
    after_compact = agy_runner.get_transcript_usage(sid, brain_dir=tmp_path, baseline=comp_base[1:])
    assert after_compact is not None
    assert after_compact["user_turns"] == 0
    assert after_compact["level"] == "ok"

    agy_runner.mark_pane_new_conversation("pane-1", sid)
    assert agy_runner._PANE_RESET_SESSION.get("pane-1") == sid
    assert "pane-1" not in agy_runner._PANE_COMPACT_BASELINE


def test_transcript_usage_checkpoint_and_fresh_screen(tmp_path: Path, monkeypatch) -> None:
    import json
    from backend import agy_runner

    sid = "conv-ckpt-789"
    logs_dir = tmp_path / sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact = logs_dir / "transcript.jsonl"
    full = logs_dir / "transcript_full.jsonl"

    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_TURNS", 3)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_STEPS", 10)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_WARN_KB", 10.0)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_TURNS", 5)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_STEPS", 20)
    monkeypatch.setattr(agy_runner, "TRANSCRIPT_CRIT_KB", 20.0)
    agy_runner._TRANSCRIPT_USAGE_CACHE.clear()

    lines = [json.dumps({"type": "USER_INPUT", "content": f"old{i}"}) for i in range(6)]
    lines.append(
        json.dumps(
            {
                "type": "CHECKPOINT",
                "source": "SYSTEM",
                "content": "# Resuming from a compaction\n\nsummary",
            }
        )
    )
    lines.append(json.dumps({"type": "USER_INPUT", "content": "after1"}))
    text = "\n".join(lines) + "\n"
    compact.write_text(text, encoding="utf-8")
    full.write_text(text, encoding="utf-8")

    usage = agy_runner.get_transcript_usage(sid, brain_dir=tmp_path)
    assert usage is not None
    assert usage["user_turns"] == 1
    assert usage["steps"] == 1
    assert usage["level"] == "ok"

    fresh_screen = (
        "      ▄▀▀▄        Antigravity CLI 1.5.25\n"
        "     ▀▀▀▀▀▀       user@example.com (Google AI Pro)\n"
        "    ▀▀▀▀▀▀▀▀      Gemini 4 Hydrogen (Medium)\n"
        "   ▄▀▀    ▀▀▄     F:/antigravity-work\n"
        "  ▄▀▀      ▀▀▄\n\n"
        "────────────────────────────────────\n"
        ">\n"
        "────────────────────────────────────\n"
        "? for shortcuts\n"
    )
    assert agy_runner._is_fresh_agy_screen(fresh_screen) is True

    fresh_auto_screen = fresh_screen.replace(
        ">\n",
        "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n",
    )
    assert agy_runner._is_fresh_agy_screen(fresh_auto_screen) is True

    active_screen = fresh_screen.replace(">\n", "> hello\n● Working on it\n>\n")
    assert agy_runner._is_fresh_agy_screen(active_screen) is False


def test_new_conversation_keeps_reset_guard_and_skips_old_session_fallback(tmp_path: Path, monkeypatch) -> None:
    import json
    import sqlite3
    from backend import agy_runner

    old_sid = "conv-old-27turns"
    logs_dir = tmp_path / "brain" / old_sid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    compact = logs_dir / "transcript.jsonl"
    full = logs_dir / "transcript_full.jsonl"
    lines = [json.dumps({"type": "USER_INPUT", "content": f"q{i}"}) for i in range(27)]
    text = "\n".join(lines) + "\n"
    compact.write_text(text, encoding="utf-8")
    full.write_text(text, encoding="utf-8")

    db_path = tmp_path / "conversation_summaries.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT,
                workspace_uris TEXT,
                status TEXT,
                last_modified_time INTEGER,
                title TEXT,
                step_count INTEGER,
                killed INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            (old_sid, json.dumps([str(tmp_path / "proj")]), "CASCADE_RUN_STATUS_IDLE", 1000, "Old Flow Music", 463, 0),
        )
        conn.commit()
    finally:
        conn.close()

    agy_runner._PANE_RESET_SESSION.clear()
    agy_runner._PANE_MAIN_SESSION_CACHE.clear()
    agy_runner._PANE_COMPACT_BASELINE.clear()
    agy_runner._PANE_FRESH_AGY_CACHE.clear()
    agy_runner._TRANSCRIPT_USAGE_CACHE.clear()

    # Repeated /new calls (second call with empty old_session_id) must preserve the reset guard.
    agy_runner.mark_pane_new_conversation("w3:p1", old_sid)
    assert agy_runner._PANE_RESET_SESSION.get("w3:p1") == old_sid
    agy_runner.mark_pane_new_conversation("w3:p1", "")
    assert agy_runner._PANE_RESET_SESSION.get("w3:p1") == old_sid

    class _FakeProc:
        def __init__(self, stdout: str) -> None:
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def _fake_subproc_run(cmd, **kwargs):
        if "pane" in cmd and "list" in cmd:
            return _FakeProc(
                json.dumps(
                    {
                        "result": {
                            "panes": [
                                {
                                    "pane_id": "w3:p1",
                                    "agent": "agy",
                                    "agent_status": "idle",
                                    "title": "What Is Your Project",
                                    "cwd": str(tmp_path / "proj"),
                                    "tab_id": "w3",
                                }
                            ]
                        }
                    }
                )
            )
        return _FakeProc(json.dumps({"result": {}}))

    monkeypatch.setattr(agy_runner.subprocess, "run", _fake_subproc_run)
    monkeypatch.setattr(agy_runner, "_is_herdr_pane_fresh_agy", lambda pane_id, ttl_sec=4.0: False)
    monkeypatch.setattr(agy_runner, "detect_herdr_pane_model", lambda *a, **kw: "Gemini 4 Hydrogen")

    panes = agy_runner._fetch_herdr_scope_panes(machine="", tab_order_base=0, brain_dir=tmp_path / "brain")
    assert len(panes) == 1
    assert panes[0]["session_id"] == ""
    assert panes[0]["transcript_usage"]["user_turns"] == 0
    assert panes[0]["transcript_usage"]["level"] == "ok"

    # Even if reset guard is cleared (e.g. server restart) or herdr still reports old agent_session,
    # "What Is Your Project" in idle state must not bind the old 27-turn session.
    agy_runner._PANE_RESET_SESSION.clear()
    panes_after_restart = agy_runner._fetch_herdr_scope_panes(machine="", tab_order_base=0, brain_dir=tmp_path / "brain")
    assert len(panes_after_restart) == 1
    assert panes_after_restart[0]["session_id"] == ""
    assert panes_after_restart[0]["transcript_usage"]["user_turns"] == 0
    assert panes_after_restart[0]["transcript_usage"]["level"] == "ok"

    def _fake_subproc_run_with_stale_session(cmd, **kwargs):
        if "pane" in cmd and "list" in cmd:
            return _FakeProc(
                json.dumps(
                    {
                        "result": {
                            "panes": [
                                {
                                    "pane_id": "w3:p1",
                                    "agent": "agy",
                                    "agent_status": "idle",
                                    "title": "What Is Your Project",
                                    "agent_session": {"value": old_sid},
                                    "cwd": str(tmp_path / "proj"),
                                    "tab_id": "w3",
                                }
                            ]
                        }
                    }
                )
            )
        return _FakeProc(json.dumps({"result": {}}))

    monkeypatch.setattr(agy_runner.subprocess, "run", _fake_subproc_run_with_stale_session)
    panes_stale_herdr = agy_runner._fetch_herdr_scope_panes(machine="", tab_order_base=0, brain_dir=tmp_path / "brain")
    assert len(panes_stale_herdr) == 1
    assert panes_stale_herdr[0]["session_id"] == ""
    assert panes_stale_herdr[0]["transcript_usage"]["user_turns"] == 0
    assert panes_stale_herdr[0]["transcript_usage"]["level"] == "ok"


def test_normalize_reply_for_dedupe_matches_terminal_and_transcript() -> None:
    from backend.server import _normalize_reply_for_dedupe

    terminal_reply = (
        "▸ Thought for 3s, 140 tokens\n\n"
        "  ㅎㅎ 잘 작동하는 걸 보니 기분이 좋네요! 😊\n\n"
        "  현재 agent-muse 프로젝트에서 Meta Muse(WEEK's Muse)와 바로 연결되어 있습니다."
    )
    transcript_reply = (
        "ㅎㅎ 잘 작동하는 걸 보니 기분이 좋네요! 😊\n\n"
        "현재 `agent-muse` 프로젝트에서 Meta Muse(`WEEK's Muse`)와 바로 연결되어 있습니다."
    )
    assert _normalize_reply_for_dedupe(terminal_reply) == _normalize_reply_for_dedupe(transcript_reply)
