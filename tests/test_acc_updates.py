from __future__ import annotations

import datetime as dt
import re
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend import agy_runner, file_service, server


REPO_ROOT = Path(__file__).resolve().parent.parent


def _fake_disk_usage(free_bytes: int):
    return shutil._ntuple_diskusage(100 * 1024**3, 100 * 1024**3 - free_bytes, free_bytes)


def test_parse_timer_duration_sec_multi_unit_formats():
    assert agy_runner._parse_timer_duration_sec("90") == 90
    assert agy_runner._parse_timer_duration_sec("30s") == 30
    assert agy_runner._parse_timer_duration_sec("3m") == 180
    assert agy_runner._parse_timer_duration_sec("1m 30s") == 90
    assert agy_runner._parse_timer_duration_sec("1h 2m 3s") == 3723
    assert agy_runner._parse_timer_duration_sec("1h30m") == 5400
    assert agy_runner._parse_timer_duration_sec("") == 0


def test_extract_active_background_tasks_multi_unit_timer_and_expiry():
    t0 = dt.datetime(2026, 12, 14, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    steps = [
        {"type": "USER_INPUT", "content": "run"},
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "tool_calls": [
                {
                    "name": "schedule",
                    "args": {
                        "DurationSeconds": "90",
                        "Prompt": "check after 90s",
                        "TimerCondition": "never",
                    },
                }
            ],
        },
        {
            "type": "GENERIC",
            "created_at": "2026-12-14T00:00:00Z",
            "content": (
                "Tool is running as a background task with task id: timer-90s\n"
                "Task Description: Timer: 1m 30s, Prompt: check after 90s"
            ),
        },
    ]

    # Active within 90s (+30s buffer)
    active = agy_runner.extract_active_background_tasks_from_steps(steps, now_ts=t0 + 80)
    assert len(active) == 1
    assert active[0]["task_id"] == "timer-90s"

    # Expired after 90s + 30s grace window
    expired = agy_runner.extract_active_background_tasks_from_steps(steps, now_ts=t0 + 125)
    assert expired == []


def test_extract_active_background_tasks_timer_condition_early_cancellation():
    t0 = dt.datetime(2026, 12, 14, 0, 0, 0, tzinfo=dt.timezone.utc).timestamp()

    # Case 1: TimerCondition="any" cancelled when another message arrives
    steps_any = [
        {"type": "USER_INPUT", "content": "start"},
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "tool_calls": [
                {
                    "name": "schedule",
                    "args": {
                        "DurationSeconds": "600",
                        "Prompt": "wait any",
                        "TimerCondition": '"any"',
                    },
                }
            ],
        },
        {
            "type": "GENERIC",
            "created_at": "2026-12-14T00:00:00Z",
            "content": (
                "Tool is running as a background task with task id: timer-any\n"
                "Task Description: Timer: 10m, Prompt: wait any"
            ),
        },
        {
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-14T00:00:15Z",
            "content": "Message from sender=worker-1: done",
        },
    ]
    assert agy_runner.extract_active_background_tasks_from_steps(steps_any, now_ts=t0 + 20) == []

    # Case 2: TimerCondition="<sender_id>" cancelled when matching task finishes
    steps_specific = [
        {"type": "USER_INPUT", "content": "start"},
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "tool_calls": [
                {
                    "name": "schedule",
                    "args": {
                        "DurationSeconds": "600",
                        "Prompt": "wait specific",
                        "TimerCondition": "bg-job-42",
                    },
                }
            ],
        },
        {
            "type": "GENERIC",
            "created_at": "2026-12-14T00:00:00Z",
            "content": (
                "Tool is running as a background task with task id: bg-job-42\n"
                "Task Description: long build"
            ),
        },
        {
            "type": "GENERIC",
            "created_at": "2026-12-14T00:00:01Z",
            "content": (
                "Tool is running as a background task with task id: timer-spec\n"
                "Task Description: Timer: 10m, Prompt: wait specific"
            ),
        },
        {
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-14T00:00:30Z",
            "content": 'Task id "bg-job-42" finished with status completed',
        },
    ]
    assert agy_runner.extract_active_background_tasks_from_steps(steps_specific, now_ts=t0 + 40) == []


def test_pane_terminal_status_and_effort_panes_payload(tmp_path):
    assert agy_runner._pane_terminal_status({"agent_status": "done"}) == "done"
    assert agy_runner._pane_terminal_status({"raw_agent_status": "done", "agent_status": "working"}) == "done"
    assert agy_runner._pane_terminal_status({"agent_status": "working"}) == "working"

    proj = tmp_path / "proj"
    proj.mkdir()
    app = server.create_app(
        base_dir=tmp_path,
        file_roots={"project": proj, "uploads": tmp_path / "uploads"},
        enable_watcher=False,
    )

    fake_res = {"ok": True, "effort": "xhigh", "previous_effort": "high", "model": "gpt-5.4 (xhigh)"}
    fake_panes = [{"pane_id": "local:1", "agent": "agy", "effort": "xhigh", "model": "gpt-5.4 (xhigh)"}]

    with (
        TestClient(app) as client,
        patch.object(server, "set_herdr_pane_effort", new=AsyncMock(return_value=fake_res)),
        patch.object(server, "list_herdr_agents", return_value=fake_panes),
    ):
        resp = client.post("/api/herdr/panes/local:1/effort", json={"effort": "xhigh"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["effort"] == "xhigh"
        assert body["panes"] == fake_panes


def test_streaming_upload_headroom_and_blocked_paths(tmp_path):
    assert file_service.MIN_FREE_BYTES_AFTER_UPLOAD == 5 * 1024 * 1024 * 1024

    with patch.object(file_service.shutil, "disk_usage", return_value=_fake_disk_usage(6 * 1024**3)):
        assert file_service.has_upload_headroom(tmp_path, 512 * 1024**2) is True
        assert file_service.has_upload_headroom(tmp_path, 2 * 1024**3) is False

    target, fh = file_service.open_upload_target("photo.PNG", uploads_dir=tmp_path)
    try:
        with fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        assert target.parent.parent == tmp_path
        info = file_service.describe_uploaded_file(target)
        assert info["kind"] == "image"
        assert info["size"] == 8
        assert info["raw_url"].startswith("/api/files/raw?path=")
    finally:
        if target.exists():
            target.unlink()

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (proj / "cert.pem").write_text("PEM\n", encoding="utf-8")
    uploads_sub = tmp_path / "uploads"
    uploads_sub.mkdir(exist_ok=True)
    app = server.create_app(
        base_dir=tmp_path,
        file_roots={"project": proj, "uploads": uploads_sub},
        enable_watcher=False,
    )
    with TestClient(app) as client:
        # Security hardening (12/12): blocked filename / extension must stay rejected on view/raw
        blocked_env = client.get("/api/files/view", params={"path": str(proj / ".env")})
        assert blocked_env.status_code == 403

        blocked_pem = client.get("/api/files/raw", params={"path": str(proj / "cert.pem")})
        assert blocked_pem.status_code == 403

        # Empty upload -> 400
        with patch.object(file_service.shutil, "disk_usage", return_value=_fake_disk_usage(10 * 1024**3)):
            empty_res = client.post("/api/files/upload?filename=empty.txt", content=b"")
            assert empty_res.status_code == 400

            # Successful streaming upload -> 200
            ok_res = client.post("/api/files/upload?filename=hello.txt", content=b"hello stream")
            assert ok_res.status_code == 200
            saved = ok_res.json()["file"]
            assert saved["name"].endswith("_hello.txt")
            assert saved["size"] == 12

        # Low disk floor -> HTTP 507 and clean temp file cleanup
        before_files = set(uploads_sub.rglob("*"))
        with patch.object(file_service.shutil, "disk_usage", return_value=_fake_disk_usage(1 * 1024**3)):
            low_disk = client.post("/api/files/upload?filename=note.txt", content=b"hello")
            assert low_disk.status_code == 507
            assert set(uploads_sub.rglob("*")) == before_files


def test_frontend_ported_features_cache_version_and_mobile_guard():
    index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    sw_js = (REPO_ROOT / "frontend" / "sw.js").read_text(encoding="utf-8")
    styles_css = (REPO_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    # Cache bust consistency: styles.css, app.js and the SW cache share one version tag
    css_ver = re.search(r"styles\.css\?v=(\d{8}-\d{2})", index_html)
    js_ver = re.search(r"app\.js\?v=(\d{8}-\d{2})", index_html)
    sw_ver = re.search(r'CACHE_NAME = "acc-shell-(\d{8}-\d{2})"', sw_js)
    assert css_ver and js_ver and sw_ver
    assert css_ver.group(1) == js_ver.group(1) == sw_ver.group(1)

    # Sketch modal, voice button, readability scale toggle
    for elem_id in (
        'id="btn-sketch"',
        'id="sketch-dialog"',
        'id="sketch-bg-canvas"',
        'id="sketch-draw-canvas"',
        'id="sketch-preview-canvas"',
        'id="btn-voice"',
        'id="btn-read-scale"',
        'id="composer-model-foot"',
        'id="effort-popover"',
    ):
        assert elem_id in index_html

    # CSS readability + attachment thumbnails + split composer + sketch
    for css_tok in (
        '[data-read-scale="large"]',
        ".md-subheading",
        ".md-code-wrap",
        ".msg-doc-body.is-collapsed",
        ".att-pill.is-image",
        ".upload-progress-bar",
        ".split-composer-card",
        ".sketch-dialog",
    ):
        assert css_tok in styles_css

    # JS functions & mobile PUT /api/workspaces guard
    for js_tok in (
        "function applyReadScale(",
        "function applySmartMessageCollapse(",
        "function collectChatGallery(",
        "function openAttachmentGalleryPreview(",
        "const voiceController = (",
        "function openSketchModalForSlot(",
        "(function initSketchModal()",
        "function syncComposerEffortBar()",
        "split-composer-card",
        "split-voice-btn",
        "split-sketch-btn",
        "loadCockpitState",
        "/api/novel/status",
        "/api/flow-music/status",
    ):
        assert js_tok in app_js

    for fn_name in (
        "syncCurrentStateIntoActiveWorkspace",
        "pushWorkspacesToServerNow",
        "scheduleSaveWorkspacesToServer",
        "savePcLayoutPrefs",
    ):
        idx = app_js.index(f"function {fn_name}(")
        snippet = app_js[idx : idx + 320]
        assert "!isDesktopViewport()" in snippet

    init_idx = app_js.index("function ensureWorkspacesInitialized(")
    init_body = app_js[init_idx : init_idx + 2000]
    assert "if (shouldPush && isDesktopViewport())" in init_body
