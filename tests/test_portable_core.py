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
        assert "/api/agents/{agent_id}/sync-web" not in route_paths


def test_frontend_js_syntax() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node is required to check frontend/app.js syntax"
    res = subprocess.run(
        [node_bin, "--check", str(REPO_ROOT / "frontend" / "app.js")],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
