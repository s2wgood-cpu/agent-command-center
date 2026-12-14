"""Tests for MuseWsDriver (optional-import safe), PickleDriver, Group Rooms, acc-room CLI, and Effort UI."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
from pathlib import Path

from fastapi.testclient import TestClient

import backend.server as server_mod
from backend.agy_runner import _inspect_agy_effort_result
from backend.group_room import (
    build_room_turn_prompt,
    is_pass_reply,
    normalize_room_members,
    parse_room_mentions,
)
from backend.muse_ws_driver import MuseWsDriver
from backend.pickle_driver import PickleDriver, SseParser, _write_json_0600, render_qr_svg, strip_pickle_bubbles
from backend.storage import HubStorage


def test_muse_ws_driver_init_and_cookie_dir(tmp_path: Path) -> None:
    drv = MuseWsDriver(cookies_dir=tmp_path / "muse_cookies")
    assert drv.cookies_dir == tmp_path / "muse_cookies"


def test_pickle_session_0600_and_safe_info(tmp_path: Path) -> None:
    drv = PickleDriver(tmp_path / "sessions", tmp_path / "bin")
    sess_path = drv._session_path("sample-bot")
    _write_json_0600(
        sess_path,
        {
            "login_session_token": "ls_secret_never_leak",
            "room_id": "room-123",
            "character_name": "샘플봇",
            "last_seq": 42,
        },
    )
    mode = stat.S_IMODE(os.stat(sess_path).st_mode)
    assert mode == 0o600
    assert drv.has_session("sample-bot") is True

    info = drv.session_info("sample-bot")
    assert info["connected"] is True
    assert info["room_id"] == "room-123"
    assert info["character_name"] == "샘플봇"
    assert info["last_seq"] == 42
    assert "login_session_token" not in info
    assert "ls_secret_never_leak" not in json.dumps(info)

    drv.logout("sample-bot")
    assert drv.has_session("sample-bot") is False


def test_pickle_sync_parses_room_id_and_character_name(tmp_path: Path, monkeypatch) -> None:
    drv = PickleDriver(tmp_path / "sessions", tmp_path / "bin")
    _write_json_0600(drv._session_path("sample-bot"), {"login_session_token": "ls_tok"})

    async def fake_req(_aid: str, _method: str, path: str, **_kw):
        if path == "/api/sync":
            return {"rooms": [{"room_id": "room-uuid-1", "kind": "character", "title": ""}], "rev": 1}
        if path == "/api/character":
            return {"name": "샘플봇"}
        return {}

    monkeypatch.setattr(drv, "_api_request", fake_req)
    res = asyncio.run(drv.sync("sample-bot"))
    assert res["room_id"] == "room-uuid-1"
    assert res["character_name"] == "샘플봇"


def test_pickle_sse_parser_and_qr_svg() -> None:
    parser = SseParser()
    frames = parser.push(
        "event: assistant\n"
        'data: {"id":"m1","seq":10,"text":"안녕하세요!"}\n\n'
        "event: responder\n"
        'data: {"state":"chat_turn_finished"}\n\n'
    )
    assert len(frames) == 2
    assert frames[0]["event"] == "assistant"
    assert json.loads(frames[0]["data"])["text"] == "안녕하세요!"

    svg = render_qr_svg("FIDO:/0123456789")
    assert "<svg" in svg
    assert 'viewBox="' in svg
    assert "pickle-qr-svg" in svg

    assert strip_pickle_bubbles("<bubble>안녕</bubble>") == "안녕"
    assert strip_pickle_bubbles("<bubble>첫째</bubble>\n<bubble>둘째</bubble>") == "첫째\n\n둘째"


def test_group_room_crud_mentions_post_and_clear(tmp_path: Path, monkeypatch) -> None:
    st = HubStorage(tmp_path / "hub.db")
    members = normalize_room_members(
        [
            {"key": "agent:muse-bot", "alias": "뮤즈", "label": "뮤즈", "color": "#6366f1"},
            {"key": "agent:pickle-bot", "alias": "피클", "label": "피클", "color": "#ef4444"},
        ]
    )
    assert len(members) == 2
    room = st.create_group_room("봇 회의실", members, topic="테스트", mode="debate", max_rounds=5)
    assert room["max_rounds"] == 3

    matched, is_all = parse_room_mentions("@피클아 @뮤즈한테 물어봐", members)
    assert is_all is False
    assert [m["key"] for m in matched] == ["agent:pickle-bot", "agent:muse-bot"]
    assert is_pass_reply("PASS") is True

    prompt1 = build_room_turn_prompt(
        room,
        members[0],
        [{"sender": "agent:pickle-bot", "content": "공유 내용", "status": "done", "meta": {"sender_label": "피클", "posted_by": "member_post"}}],
        round_num=1,
        max_rounds=3,
    )
    assert "[사용자 지시로 공유 · 피클]" in prompt1
    assert "PASS 금지" in prompt1

    app = server_mod.create_app(base_dir=tmp_path, enable_watcher=False)
    monkeypatch.setattr(server_mod, "list_herdr_agents", lambda **_kw: [])
    with TestClient(app) as client:
        r_create = client.post(
            "/api/rooms",
            json={"name": "토론방", "mode": "debate", "max_rounds": 2, "members": members},
        )
        assert r_create.status_code == 200
        rid = r_create.json()["room"]["id"]

        r_auto = client.post(
            "/api/rooms/토론방/post",
            json={"content": "의견 나눠보자", "sender_key": "agent:muse-bot"},
        )
        assert r_auto.status_code == 200
        assert r_auto.json()["triggered_speakers"] == ["agent:pickle-bot"]

        r_silent = client.post(
            f"/api/rooms/{rid}/post",
            json={"content": "조용히 공유", "sender_key": "agent:muse-bot", "trigger_replies": False},
        )
        assert r_silent.status_code == 200
        assert r_silent.json()["triggered_speakers"] == []

        r_clear = client.post(f"/api/rooms/{rid}/send", json={"content": "/new"})
        assert r_clear.status_code == 200
        assert r_clear.json()["cleared"] >= 1

        assert client.delete(f"/api/rooms/{rid}").status_code == 200


def test_effort_inspection_and_acc_room_cli() -> None:
    ok, _, _, msg = _inspect_agy_effort_result("> /effort high\n⎿  Effort isn't adjustable for Orchestrator (Neon).", "high")
    assert ok is False
    assert "Effort 변경 불가" in msg

    cli_path = Path(__file__).resolve().parents[1] / "scripts" / "acc_room.py"
    spec = importlib.util.spec_from_file_location("acc_room_cli", cli_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod.build_parser().parse_args(["post", "봇 회의실", "안녕", "--as", "herdr:w2:p28", "--no-trigger"])
    assert args.cmd == "post"
    assert args.no_trigger is True


def test_frontend_markup_and_no_duplicate_room_blocks() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "frontend" / "index.html").read_text("utf-8")
    for needle in (
        'id="room-list"',
        'id="btn-clear-room"',
        'id="pickle-qr-dialog"',
        'id="group-room-dialog"',
        'id="composer-model-foot"',
        'id="btn-effort-trigger"',
        'value="muse_ws"',
        'value="pickle_sse"',
    ):
        assert needle in html

    app_js = (root / "frontend" / "app.js").read_text("utf-8")
    assert app_js.count('avatar.textContent = "💬"') == 1


def test_pickle_inline_images_and_attachment_proxy(tmp_path: Path, monkeypatch) -> None:
    from backend.pickle_driver import rewrite_pickle_inline_images

    rewritten = rewrite_pickle_inline_images(
        "sample-bot",
        "![대표](workdir/hero.png)",
        {"workdir/hero.png": "attachments/2026-12-09/hero.png", "bad": "../secret.txt"},
    )
    assert "/api/pickle/sample-bot/attachment?path=attachments/2026-12-09/hero.png" in rewritten
    assert "secret.txt" not in rewritten

    app = server_mod.create_app(base_dir=tmp_path, enable_watcher=False)
    monkeypatch.setattr(server_mod, "list_herdr_agents", lambda **_kw: [])
    app.state.runtime.store.upsert_agent(
        {"id": "sample-bot", "name": "Sample", "driver": "pickle_sse", "inbox_id": "sample-bot"}
    )

    async def fake_fetch(aid: str, rel_path: str, *, thumbnail: bool = False):
        if ".." in rel_path:
            raise ValueError("invalid path")
        return (b"\x89PNG\r\n\x1a\n", "image/jpeg" if thumbnail else "image/png")

    monkeypatch.setattr(app.state.runtime.pickle, "fetch_attachment", fake_fetch)
    with TestClient(app) as client:
        assert client.get("/api/pickle/sample-bot/attachment?path=../x").status_code == 400
        r = client.get("/api/pickle/sample-bot/attachment?path=attachments/2026-12-09/hero.png&thumb=1")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/jpeg")


def test_audit_fixes_critical_security_medium_regressions(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import pytest
    from backend import file_service as fs_mod
    from backend.config_store import ConfigStore
    from backend.group_room import build_room_turn_prompt, normalize_room_members
    from backend.pickle_driver import PickleDriver

    root = Path(__file__).resolve().parents[1]
    app_js = (root / "frontend" / "app.js").read_text("utf-8")

    # C-1, C-4, C-5, H-3 JS invariants
    sync_comp_start = app_js.index("function syncComposerTargetBar()")
    sync_comp_end = app_js.index("\nfunction isHerdrPaneBusy(")
    sync_comp_body = app_js[sync_comp_start:sync_comp_end]
    assert "avatar." not in sync_comp_body
    assert "syncComposerTargetBar();" not in sync_comp_body

    sync_hdr_start = app_js.index("function syncStageHeader()")
    sync_hdr_end = app_js.index("\nfunction renderWelcomeStage(")
    assert 'if (cur.kind === "room")' in app_js[sync_hdr_start:sync_hdr_end]
    assert 'if (parsed.kind === "room")' in app_js
    assert app_js.count('type === "agents_updated"') == 1
    assert "safeCssColor(" in app_js

    # C-2: no undefined agent_id in PickleDriver.send_prompt
    pickle_src = (root / "backend" / "pickle_driver.py").read_text("utf-8")
    assert "rewrite_pickle_inline_images(agent_id, txt" not in pickle_src
    assert "rewrite_pickle_inline_images(aid, txt" in pickle_src

    # C-3: health_check accepts dict & str, and /api/agents/{id}/health returns 200 (not 500)
    drv = PickleDriver(sessions_dir=tmp_path / "sessions", bin_dir=tmp_path / "bin")
    res_dict = asyncio.run(drv.health_check({"id": "sample-bot"}))
    assert res_dict["auth_required"] is True

    # H-3: color sanitization in ConfigStore & group_room
    store = ConfigStore(tmp_path / "agents.json")
    saved_ag = store.upsert_agent(
        {"id": "colorbot", "name": "ColorBot", "driver": "git_poll", "color": '" onclick="alert(1)'}
    )
    assert saved_ag["color"] == "#6366f1"
    members = normalize_room_members([{"key": "agent:colorbot", "label": "Color", "color": "javascript:x"}])
    assert members[0]["color"] == "#6366f1"

    # M-1: latest group room message retained when prior messages exceed 4,500 chars
    long_old = "가" * 4500
    prompt = build_room_turn_prompt(
        {"name": "토론방", "topic": "테스트"},
        {"key": "agent:bot1", "label": "봇1", "alias": "봇1"},
        [
            {"sender": "user", "status": "done", "content": f"OLD_MARKER {long_old}"},
            {"sender": "user", "status": "done", "content": "LATEST_MARKER 반드시 반영"},
        ],
    )
    assert "LATEST_MARKER" in prompt
    assert "OLD_MARKER" not in prompt

    # M-4: IPv4-mapped IPv6 allowed for private/loopback, blocked for public IP
    assert server_mod.is_allowed_ip("::ffff:127.0.0.1") is True
    assert server_mod.is_allowed_ip("::ffff:192.168.1.5") is True
    assert server_mod.is_allowed_ip("::ffff:8.8.8.8") is False

    # H-1, H-2, H-4, C-3 endpoints & blocked files
    proj = tmp_path / "proj"
    proj.mkdir()
    html_file = proj / "xss.html"
    html_file.write_text("<script>alert(1)</script>", encoding="utf-8")
    svg_file = proj / "icon.svg"
    svg_file.write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")
    key_file = proj / "server.pem"
    key_file.write_text("SECRET", encoding="utf-8")
    db_file = proj / "hub.db"
    db_file.write_text("SECRET", encoding="utf-8")
    (proj / "pickle_sessions").mkdir()
    psess = proj / "pickle_sessions" / "cherry.json"
    psess.write_text("{}", encoding="utf-8")

    with pytest.raises(PermissionError):
        fs_mod.resolve_safe_path(str(key_file), roots={"project": proj})
    with pytest.raises(PermissionError):
        fs_mod.resolve_safe_path(str(db_file), roots={"project": proj})
    with pytest.raises(PermissionError):
        fs_mod.resolve_safe_path(str(psess), roots={"project": proj})
    with pytest.raises(PermissionError):
        fs_mod.resolve_safe_path(str(html_file), roots={})

    listed_names = {item["name"] for item in fs_mod.list_directory(str(proj), roots={"project": proj})["items"]}
    assert "server.pem" not in listed_names
    assert "hub.db" not in listed_names
    assert "pickle_sessions" not in listed_names

    app = server_mod.create_app(base_dir=tmp_path, file_roots={"project": proj, "uploads": tmp_path / "uploads"}, enable_watcher=False)
    monkeypatch.setattr(server_mod, "list_herdr_agents", lambda **_kw: [])
    app.state.runtime.store.upsert_agent({"id": "sample-bot", "name": "Sample", "driver": "pickle_sse"})

    with TestClient(app) as client:
        r_health = client.post("/api/agents/sample-bot/health")
        assert r_health.status_code == 200
        assert r_health.json()["auth_required"] is True

        r_html = client.get("/api/files/raw", params={"path": str(html_file)})
        assert r_html.status_code == 200
        assert "attachment" in r_html.headers.get("content-disposition", "")
        assert "sandbox" in r_html.headers.get("content-security-policy", "")

        r_svg = client.get("/api/files/raw", params={"path": str(svg_file)})
        assert r_svg.status_code == 200
        assert "inline" in r_svg.headers.get("content-disposition", "")
        assert "sandbox" in r_svg.headers.get("content-security-policy", "")

        # Streaming unlimited uploads (>25MB allowed; only blocked with 507 when free disk drops below safety floor)
        monkeypatch.setattr(server_mod, "has_upload_headroom", lambda *_a, **_k: True)
        r_big = client.post("/api/files/upload?filename=big.bin", content=b"x" * (fs_mod.MAX_UPLOAD_BYTES + 1024))
        assert r_big.status_code == 200
        assert r_big.json()["file"]["size"] == fs_mod.MAX_UPLOAD_BYTES + 1024

        monkeypatch.setattr(server_mod, "has_upload_headroom", lambda *_a, **_k: False)
        r_low = client.post("/api/files/upload?filename=nospace.bin", content=b"x")
        assert r_low.status_code == 507
        assert not list((tmp_path / "uploads").rglob("*nospace*"))

    # L-1: misplaced batch file removed
    assert not (root / "powershell -NoProfile -ExecutionPol.bat").exists()
