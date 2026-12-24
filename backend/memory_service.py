"""Read-only local Markdown search service powered by local-md-rag."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

from local_md_rag import web_ui as md_rag_web


def resolve_memory_vault_dir(explicit: Optional[Path] = None) -> Path:
    """Resolve the Markdown vault directory from explicit arg or env vars."""
    if explicit is not None:
        return Path(explicit).expanduser()
    raw = os.environ.get("MD_RAG_VAULT_DIR", "").strip() or os.environ.get("OBSIDIAN_VAULT_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "Obsidian" / "my-vault"


class ReadOnlyMemoryService:
    """Read-only wrapper around local-md-rag VaultUIBackend for manuscript/memo search."""

    def __init__(
        self,
        *,
        vault_dir: Optional[Path] = None,
        db_path: Path,
        app_label: str = "메모리 검색 (읽기 전용)",
    ) -> None:
        self.vault_dir = resolve_memory_vault_dir(vault_dir).resolve()
        self.db_path = Path(db_path).expanduser().resolve()
        self.app_label = app_label
        self._backend: Optional[md_rag_web.VaultUIBackend] = None

    def _get_backend(self) -> md_rag_web.VaultUIBackend:
        if not self.vault_dir.exists() or not self.vault_dir.is_dir():
            raise FileNotFoundError(f"Vault directory not found: {self.vault_dir}")
        if self._backend is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            # Keep read_only=False internally only so local data/md_rag_index.db
            # auto-indexes .md files on search; all vault-mutating APIs remain blocked.
            self._backend = md_rag_web.VaultUIBackend(
                vault_dir=self.vault_dir,
                db_path=self.db_path,
                read_only=False,
                app_label=self.app_label,
            )
        return self._backend

    def get_overview(self) -> Dict[str, Any]:
        data = dict(self._get_backend().get_overview())
        data["read_only"] = True
        return data

    def get_graph(
        self,
        *,
        include_archive: bool = True,
        semantic_bridges: bool = True,
        bridge_min_sim: float = 0.78,
    ) -> Dict[str, Any]:
        return self._get_backend().get_graph(
            include_archive=include_archive,
            semantic_bridges=semantic_bridges,
            bridge_min_sim=bridge_min_sim,
        )

    def run_search(
        self,
        query: str,
        *,
        limit: int = 12,
        chunks: bool = True,
        semantic: Optional[bool] = None,
        active_only: bool = False,
        category: str = "",
        category_only: bool = False,
        folder: str = "",
    ) -> Dict[str, Any]:
        return self._get_backend().run_search(
            query,
            limit=limit,
            chunks=chunks,
            semantic=semantic,
            active_only=active_only,
            category=category,
            category_only=category_only,
            folder=folder,
        )

    def get_note(self, rel_path: str) -> Dict[str, Any]:
        return self._get_backend().get_note(rel_path)

    def list_worklogs(self) -> Dict[str, Any]:
        return self._get_backend().list_worklogs()

    def get_audit(self) -> Dict[str, Any]:
        return self._get_backend().get_audit()

    def get_mcp_configs(self) -> Dict[str, Any]:
        return self._get_backend().get_mcp_configs()

    @staticmethod
    def resolve_asset(asset_name: str) -> Optional[Path]:
        return md_rag_web._resolve_static_asset(md_rag_web.UI_ASSETS_DIR, asset_name)
