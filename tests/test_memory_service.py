"""Tests for read-only local-md-rag integration in Agent Command Center."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.server import create_app


def _make_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "knowledge").mkdir(parents=True)
    (vault / "private-vault").mkdir(parents=True)
    (vault / "knowledge" / "manuscript_notes.md").write_text(
        "# 제12화 설정 메모\n\n## 핵심 복선\n\n푸른 등대 아래의 지하 수로는 만조 때만 열린다.\n",
        encoding="utf-8",
    )
    (vault / "private-vault" / "secret.md").write_text(
        "# 비밀\n\n절대비밀토큰XYZ\n",
        encoding="utf-8",
    )
    return vault


def test_memory_readonly_routes(tmp_path: Path, monkeypatch) -> None:
    vault = _make_vault(tmp_path)
    monkeypatch.setenv("MD_RAG_VAULT_DIR", str(vault))

    app = create_app(
        base_dir=Path(__file__).resolve().parent.parent,
        config_path=tmp_path / "agents.json",
        db_path=tmp_path / "data" / "hub.db",
        file_roots={"workspace": tmp_path},
        enable_watcher=False,
    )

    with TestClient(app) as client:
        r_redir = client.get("/memory", follow_redirects=False)
        assert r_redir.status_code == 307
        assert r_redir.headers["location"] == "/memory/"

        r_idx = client.get("/memory/")
        assert r_idx.status_code == 200
        assert "AI Memory Observatory" in r_idx.text
        assert r_idx.headers.get("x-content-type-options") == "nosniff"
        assert 'id="parent-home-link" target="_top"' in r_idx.text

        r_asset = client.get("/memory/assets/app-api.js")
        assert r_asset.status_code == 200
        assert "API_BASE" in r_asset.text

        r_ov = client.get("/memory/api/overview")
        assert r_ov.status_code == 200
        ov = r_ov.json()
        assert ov["ok"] is True
        assert ov["read_only"] is True
        assert ov["stats"]["secret_vault_count"] == 0

        # Index DB must live under local data/, never inside the vault
        assert (tmp_path / "data" / "md_rag_index.db").exists()
        assert not (vault / ".local-md-rag").exists()

        r_search = client.get("/memory/api/search", params={"q": "지하 수로 만조", "chunks": "true"})
        assert r_search.status_code == 200
        sr = r_search.json()
        assert sr["ok"] is True
        assert len(sr["results"]) >= 1
        assert sr["results"][0]["rel_path"] == "knowledge/manuscript_notes.md"

        r_priv = client.get("/memory/api/search", params={"q": "절대비밀토큰XYZ"})
        assert r_priv.status_code == 200
        assert r_priv.json()["results"] == []

        r_note = client.get("/memory/api/note", params={"path": "knowledge/manuscript_notes.md"})
        assert r_note.status_code == 200
        assert "만조" in r_note.json()["content"]

        for blocked in ("/memory/api/sync", "/memory/api/worklogs/demote", "/memory/api/test-embed"):
            r_post = client.post(blocked, json={})
            assert r_post.status_code == 403
            assert r_post.json()["error"] == "Read-only search mode"
