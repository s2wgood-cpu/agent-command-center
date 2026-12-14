from __future__ import annotations

import base64
import json

from fastapi.testclient import TestClient

from backend import server as server_mod
from backend import voice_transcribe as vt


def _client(tmp_path):
    cfg = tmp_path / "agents.json"
    cfg.write_text(json.dumps({"agents": [], "settings": {}}), encoding="utf-8")
    app = server_mod.create_app(
        base_dir=tmp_path,
        config_path=cfg,
        db_path=tmp_path / "hub.db",
        file_roots={"project": tmp_path},
        enable_watcher=False,
    )
    return TestClient(app)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_transcribe_endpoint_returns_text(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server_mod, "transcribe_sync", lambda audio, mime: f"{mime}:{len(audio)}")
    with _client(tmp_path) as c:
        r = c.post("/api/voice/transcribe", json={"mime_type": "audio/webm;codecs=opus", "audio_base64": _b64(b"abc")})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "text": "audio/webm:3"}


def test_transcribe_endpoint_rejects_bad_input(tmp_path) -> None:
    with _client(tmp_path) as c:
        assert c.post("/api/voice/transcribe", json={"mime_type": "text/plain", "audio_base64": _b64(b"x")}).status_code == 415
        assert c.post("/api/voice/transcribe", json={"mime_type": "audio/webm", "audio_base64": ""}).status_code == 400
        assert c.post("/api/voice/transcribe", json={"mime_type": "audio/webm", "audio_base64": "!!notb64"}).status_code == 400
        big = _b64(b"0" * (vt.MAX_AUDIO_BYTES + 1))
        assert c.post("/api/voice/transcribe", json={"mime_type": "audio/webm", "audio_base64": big}).status_code == 413


def test_transcribe_sync_retries_next_key_on_429(monkeypatch) -> None:
    monkeypatch.setattr(vt, "_read_gemini_free_keys", lambda: [("a", "k1"), ("b", "k2")])
    calls: list[str] = []

    class R:
        def __init__(self, code, body=None):
            self.status_code, self._b = code, body

        def json(self):
            return self._b

    def fake_post(url, headers, json, timeout):
        calls.append(headers["x-goog-api-key"])
        if len(calls) == 1:
            return R(429)
        return R(200, {"candidates": [{"content": {"parts": [{"text": " 에이전트 상태 알려줘 "}]}}]})

    monkeypatch.setattr(vt.httpx, "post", fake_post)
    assert vt.transcribe_sync(b"x", "audio/webm") == "에이전트 상태 알려줘"
    assert calls == ["k1", "k2"]


def test_transcribe_sync_falls_back_to_next_model_on_timeout(monkeypatch) -> None:
    monkeypatch.setattr(vt, "_read_gemini_free_keys", lambda: [("a", "k1")])
    seen: list[str] = []

    class R:
        status_code = 200

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    def fake_post(url, headers, json, timeout):
        seen.append(url.split("models/")[1].split(":")[0])
        assert timeout <= 10
        if len(seen) == 1:
            raise vt.httpx.ReadTimeout("slow")
        return R()

    monkeypatch.setattr(vt.httpx, "post", fake_post)
    assert vt.transcribe_sync(b"x", "audio/webm") == "ok"
    assert seen == ["gemini-3.5-transcribe", "gemini-transcribe-1"]


def test_read_gemini_free_keys_from_env_and_fallback_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_FREE_KEYS", "free1=key-a,key-b")
    monkeypatch.setenv("GEMINI_API_KEY", "key-b")
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    key_file = tmp_path / "gemini_keys.json"
    key_file.write_text(
        json.dumps(
            {
                "gemini_api_keys": [
                    {"name": "paid-acct", "tier": "Tier 1", "key": "paid-key"},
                    {"name": "free-acct", "key": "key-c"},
                ]
            }
        ),
        encoding="utf-8",
    )
    keys = vt._read_gemini_free_keys(keys_path=key_file)
    assert keys == [("free1", "key-a"), ("env#2", "key-b"), ("free-acct", "key-c")]
