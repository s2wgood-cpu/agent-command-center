"""JSON config store for agents & hub settings."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "shared_git_repo": "",
    "git_poll_seconds": 8,
    "auto_relay_wake": True,
    "macos_notify": False,
    "discord_webhook_url": "",
    "slack_webhook_url": "",
}

VALID_DRIVERS = {"git_poll", "local_agy", "muse_ws", "pickle_sse"}
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")


def _sanitize_hex_color(raw: Any, default: str = "#6366f1") -> str:
    cand = str(raw or "").strip()
    return cand if _HEX_COLOR_RE.fullmatch(cand) else default


class ConfigStore:
    """Thread-safe atomic JSON store for config/agents.json."""

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if not self.config_path.exists():
            self._write({"settings": dict(DEFAULT_SETTINGS), "agents": []})

    def _read(self) -> dict[str, Any]:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        settings = dict(DEFAULT_SETTINGS)
        settings.update(raw.get("settings") or {})
        agents = list(raw.get("agents") or [])
        workspaces = self._normalize_workspaces(raw.get("workspaces"))
        return {"settings": settings, "agents": agents, "workspaces": workspaces}

    @staticmethod
    def _normalize_workspaces(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"tabs": [], "active_id": ""}
        raw_tabs = raw.get("tabs")
        if not isinstance(raw_tabs, list):
            return {"tabs": [], "active_id": ""}

        cleaned_tabs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_tabs[:12]):
            if not isinstance(item, dict):
                continue
            tab_id = str(item.get("id") or "").strip()[:48]
            if not tab_id or tab_id in seen_ids:
                tab_id = f"ws-{idx + 1}"
                while tab_id in seen_ids:
                    tab_id = f"{tab_id}-{len(seen_ids)}"
            seen_ids.add(tab_id)

            name = str(item.get("name") or "").strip()[:24] or f"{idx + 1}번탭"
            layout = str(item.get("layout") or "1").strip()
            if layout == "2x2":
                layout = "4"
            if layout not in {"1", "2", "3", "4"}:
                layout = "1"

            raw_slots = item.get("slots")
            slots: list[str] = []
            if isinstance(raw_slots, list):
                for s in raw_slots[:4]:
                    val = str(s or "").strip()
                    if val:
                        slots.append(val)

            try:
                focused_slot = int(item.get("focused_slot", 0))
            except (TypeError, ValueError):
                focused_slot = 0
            focused_slot = max(0, min(3, focused_slot))

            cleaned_tabs.append(
                {
                    "id": tab_id,
                    "name": name,
                    "layout": layout,
                    "slots": slots,
                    "focused_slot": focused_slot,
                }
            )

        active_id = str(raw.get("active_id") or "").strip()
        if cleaned_tabs and active_id not in seen_ids:
            active_id = cleaned_tabs[0]["id"]
        elif not cleaned_tabs:
            active_id = ""

        return {"tabs": cleaned_tabs, "active_id": active_id}

    def get_workspaces(self) -> dict[str, Any]:
        return self.get_all()["workspaces"]

    def save_workspaces(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            data["workspaces"] = self._normalize_workspaces(payload)
            self._write(data)
            return data["workspaces"]

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.config_path)

    def get_all(self) -> dict[str, Any]:
        with self._lock:
            return self._read()

    def get_settings(self) -> dict[str, Any]:
        return self.get_all()["settings"]

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            allowed_keys = set(DEFAULT_SETTINGS.keys())
            for k, v in patch.items():
                if k in allowed_keys:
                    data["settings"][k] = v
            poll = int(data["settings"].get("git_poll_seconds", 8))
            data["settings"]["git_poll_seconds"] = max(3, min(poll, 300))
            self._write(data)
            return data["settings"]

    def list_agents(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        agents = self.get_all()["agents"]
        if include_disabled:
            return agents
        return [a for a in agents if a.get("enabled", True)]

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        for agent in self.list_agents(include_disabled=True):
            if agent.get("id") == agent_id:
                return agent
        return None

    def find_by_inbox_id(self, inbox_id: str) -> list[dict[str, Any]]:
        return [
            a
            for a in self.list_agents(include_disabled=False)
            if a.get("inbox_id") == inbox_id
        ]

    @staticmethod
    def _normalize_agent(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
        base = dict(existing or {})
        agent_id = (payload.get("id") or base.get("id") or "").strip().lower()
        if not ID_PATTERN.match(agent_id):
            raise ValueError("에이전트 ID는 영문 소문자/숫자/-/_ 만 허용됩니다 (최대 32자).")

        driver = payload.get("driver", base.get("driver", "local_agy"))
        if driver not in VALID_DRIVERS:
            raise ValueError(f"지원하지 않는 driver입니다: {driver}")

        default_mode = payload.get("default_mode", base.get("default_mode"))
        if not default_mode:
            default_mode = "direct" if driver in {"local_agy", "muse_ws", "pickle_sse"} else "git_only"

        merged = {
            "id": agent_id,
            "name": (payload.get("name") or base.get("name") or agent_id).strip(),
            "driver": driver,
            "default_mode": default_mode,
            "inbox_id": (payload.get("inbox_id") or base.get("inbox_id") or agent_id).strip().lower(),
            "enabled": bool(payload.get("enabled", base.get("enabled", True))),
            "color": _sanitize_hex_color(payload.get("color") or base.get("color"), "#6366f1"),
            "description": (payload.get("description") if "description" in payload else base.get("description", "")).strip(),
        }
        if driver == "git_poll":
            merged["poll_interval_min"] = int(payload.get("poll_interval_min", base.get("poll_interval_min", 5)))
        elif driver == "muse_ws":
            merged["profile_id"] = (payload.get("profile_id") if "profile_id" in payload else base.get("profile_id", "")).strip()
            merged["profile_name"] = (payload.get("profile_name") if "profile_name" in payload else base.get("profile_name", "")).strip()
            merged["browser"] = (payload.get("browser") if "browser" in payload else base.get("browser", "chrome")).strip() or "chrome"
        elif driver == "local_agy":
            default_cwd = os.environ.get("ACC_WORKSPACE_DIR") or str(Path.home())
            merged["cwd"] = (payload.get("cwd") or base.get("cwd") or default_cwd).strip()
            merged["model"] = (payload.get("model") if "model" in payload else base.get("model", "")).strip()
            merged["herdr_match"] = (
                payload.get("herdr_match") if "herdr_match" in payload else base.get("herdr_match", "")
            ).strip()
        return merged

    def upsert_agent(self, payload: dict[str, Any], *, agent_id: str | None = None, create_only: bool = False) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            agents = data["agents"]
            target_id = (agent_id or payload.get("id") or "").strip().lower()
            idx = next((i for i, a in enumerate(agents) if a.get("id") == target_id), None)
            if create_only and idx is not None:
                raise ValueError(f"이미 존재하는 에이전트 ID입니다: {target_id}")
            if agent_id is not None and idx is None:
                raise KeyError(f"에이전트를 찾을 수 없습니다: {target_id}")

            existing = agents[idx] if idx is not None else None
            if agent_id:
                payload = {**payload, "id": agent_id}
            normalized = self._normalize_agent(payload, existing)
            if idx is not None:
                agents[idx] = normalized
            else:
                agents.append(normalized)
            self._write(data)
            return normalized

    def delete_agent(self, agent_id: str) -> bool:
        with self._lock:
            data = self._read()
            before = len(data["agents"])
            data["agents"] = [a for a in data["agents"] if a.get("id") != agent_id]
            if len(data["agents"]) == before:
                return False
            self._write(data)
            return True

