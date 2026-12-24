"""FastAPI + WebSocket hub server and background GitWatcher."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .agy_runner import (
    ALLOWED_SLASH_COMMANDS,
    EFFORT_LEVEL_CHOICES,
    answer_herdr_approval,
    answer_herdr_question,
    check_agy_binary,
    detect_active_task_steps,
    detect_pending_ask_question,
    detect_terminal_approval_prompt,
    find_herdr_pane_by_id,
    find_matching_user_input_step,
    get_allowed_slash_commands,
    get_latest_omo_reply,
    get_latest_transcript_reply,
    interrupt_herdr_pane,
    switch_herdr_pane_account,
    is_subagent_transcript,
    list_herdr_agents,
    list_running_agy_processes,
    mark_herdr_pane_interrupted,
    parse_slash_command,
    read_herdr_pane,
    read_omo_transcript_history,
    read_transcript_history,
    run_agy_turn,
    run_herdr_agy_turn,
    run_herdr_pane_turn,
    run_herdr_slash_command,
    send_herdr_keys,
    send_herdr_text,
    set_herdr_pane_effort,
    slash_unsupported_error,
    upload_file_to_remote_machine,
)
from .group_room import GroupRoomEngine, normalize_room_members
from .muse_ws_driver import MuseWsDriver
from .pickle_driver import PickleDriver
from .cockpit_service import (
    AGY_QUOTA_CACHE_TTL_SEC,
    FLOW_MUSIC_SCAN_SCRIPT,
    FLOW_SCAN_SCRIPT,
    load_cockpit_state,
    parse_agy_usage_text,
    save_agy_quota_cache,
)
from .flow_music_service import load_flow_music_status
from .memory_service import ReadOnlyMemoryService
from .novel_service import load_novel_status
from .config_store import ConfigStore
from .file_service import (
    DEFAULT_ALLOWED_ROOTS,
    MIN_FREE_BYTES_AFTER_UPLOAD,
    build_content_disposition,
    classify_file,
    describe_uploaded_file,
    get_default_allowed_roots,
    has_upload_headroom,
    list_directory,
    list_roots,
    open_upload_target,
    read_file_preview,
    resolve_safe_path,
    save_uploaded_file,
)
from .git_bus import (
    async_create_and_push_request,
    async_get_remote_head_sha,
    async_sync_repo,
    get_recent_commits,
    read_repo_file,
    scan_inbox,
)
from .notifier import send_notifications
from .storage import HubStorage
from .voice_transcribe import VoiceError, decode_audio, transcribe_sync

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("hub.server")

ALLOWED_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),  # Tailscale IPv6
)


def is_allowed_ip(host: str | None) -> bool:
    if not host or host in {"testclient", "localhost"}:
        return True
    clean = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in ALLOWED_NETWORKS)


class ConnectionManager:
    """Broadcasts real-time events to connected web clients."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._get_lock():
            self.clients.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._get_lock():
            self.clients.discard(ws)

    async def broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        payload = json.dumps({"type": event_type, "data": data, "ts": time.time()}, ensure_ascii=False)
        async with self._get_lock():
            targets = list(self.clients)
        stale: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_text(payload)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._get_lock():
                for ws in stale:
                    self.clients.discard(ws)


_THOUGHT_BANNER_RE = re.compile(r"^\s*(?:[▸▶▼▾]\s*)?Thought for[^\n]*(?:\n+|$)", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"(^|\n)\s*#{1,6}\s+")


def _normalize_reply_for_dedupe(text: str) -> str:
    """Normalize terminal-captured and transcript replies so duplicates match."""
    cleaned = _THOUGHT_BANNER_RE.sub("", str(text or ""))
    cleaned = _MD_HEADING_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"[`*_~]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


class HubRuntime:
    """Shared runtime orchestrating storage, config, drivers, and GitWatcher."""

    def __init__(
        self,
        *,
        base_dir: Path,
        config_path: Path,
        db_path: Path,
        file_roots: dict[str, Path] | None = None,
        enable_watcher: bool = True,
    ) -> None:
        self.base_dir = base_dir
        self.store = ConfigStore(config_path)
        self.storage = HubStorage(db_path)
        self.muse_ws = MuseWsDriver(cookies_dir=self.base_dir / "data" / "muse_cookies")
        self.pickle = PickleDriver(
            sessions_dir=self.base_dir / "data" / "pickle_sessions",
            bin_dir=self.base_dir / "data" / "bin",
        )
        self.group_rooms = GroupRoomEngine(self)
        self.ws = ConnectionManager()
        self.enable_watcher = enable_watcher
        self.file_roots: dict[str, Path] = dict(file_roots) if file_roots is not None else {
            **get_default_allowed_roots(),
            "uploads": base_dir / "data" / "uploads",
        }
        if "uploads" in self.file_roots:
            self.file_roots["uploads"].mkdir(parents=True, exist_ok=True)
        self.agent_status: dict[str, dict[str, Any]] = {}
        self._last_remote_sha: str = ""
        self._last_herdr_sig: str = ""
        self._active_herdr_panes: dict[str, int] = {}
        self._herdr_last_step: dict[str, tuple[str, int]] = {}
        self._recent_sends: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._dedupe_window_sec: float = 5.0
        self._watcher_task: asyncio.Task[None] | None = None
        self._herdr_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._stop_event: asyncio.Event | None = None

    def check_or_reserve_send(self, scope: str, sig: str) -> dict[str, Any] | None:
        """Synchronously return a deduplicated response if sent recently, or reserve the slot."""
        now = time.monotonic()
        stale_cutoff = now - self._dedupe_window_sec * 4
        stale_keys = [k for k, (ts, _) in self._recent_sends.items() if ts < stale_cutoff]
        for k in stale_keys:
            self._recent_sends.pop(k, None)

        key = (scope, sig)
        existing = self._recent_sends.get(key)
        if existing and (now - existing[0]) <= self._dedupe_window_sec:
            return {**existing[1], "deduplicated": True}

        self._recent_sends[key] = (now, {"ok": True})
        return None

    def update_recent_send(self, scope: str, sig: str, response: dict[str, Any]) -> None:
        self._recent_sends[(scope, sig)] = (time.monotonic(), dict(response))

    def release_recent_send(self, scope: str, sig: str) -> None:
        self._recent_sends.pop((scope, sig), None)

    def acquire_active_herdr_pane(self, pane_id: str) -> None:
        self._active_herdr_panes[pane_id] = self._active_herdr_panes.get(pane_id, 0) + 1

    def release_active_herdr_pane(self, pane_id: str) -> None:
        rem = self._active_herdr_panes.get(pane_id, 1) - 1
        if rem <= 0:
            self._active_herdr_panes.pop(pane_id, None)
        else:
            self._active_herdr_panes[pane_id] = rem

    def track_task(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _seed_seen_inbox(self) -> None:
        repo = self.store.get_settings().get("shared_git_repo", "")
        if not repo or not Path(repo).exists():
            return
        scanned = scan_inbox(repo)
        existing = self.storage.get_seen_inbox()
        for item in scanned["items"]:
            if item["file_key"] not in existing:
                self.storage.mark_inbox_seen(item["file_key"], item["state"])

    async def start(self) -> None:
        self._stop_event = asyncio.Event()
        self.storage.fail_stale_streaming_messages()
        self._seed_seen_inbox()
        await self.process_inbox_changes(trigger_source="startup", allow_relay=False)
        if self.enable_watcher:
            self._watcher_task = asyncio.create_task(self._git_watcher_loop())
            self._herdr_task = asyncio.create_task(self._herdr_watcher_loop())

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        for task in (self._watcher_task, self._herdr_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        for t in list(self._background_tasks):
            t.cancel()
        for drv in (self.pickle, self.muse_ws):
            close_fn = getattr(drv, "close", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    pass

    async def sync_herdr_transcript_replies(
        self,
        panes: list[dict[str, Any]],
        *,
        brain_dir: Path | None = None,
    ) -> int:
        """Backfill missed or late `agy` responses from transcript.jsonl for active Herdr channels."""
        active_channels = set(self.storage.list_active_herdr_channels())
        if not active_channels:
            return 0

        synced_count = 0
        settings = self.store.get_settings()

        for pane in panes:
            is_agy = pane.get("agent") == "agy" and bool(pane.get("session_id"))
            is_omo = pane.get("agent") == "pi" and bool(pane.get("cwd")) and not pane.get("machine")
            if not (is_agy or is_omo):
                continue
            pane_id = pane["pane_id"]
            channel_id = f"herdr:{pane_id}"
            if channel_id not in active_channels or pane_id in self._active_herdr_panes:
                continue
            if pane.get("agent_status") not in {"idle", "done", "shell"}:
                continue

            machine = pane.get("machine", "")
            latest_msg = self.storage.get_latest_channel_message(channel_id)
            watermark = self._herdr_last_step.get(pane_id)

            if is_agy:
                session_id = pane["session_id"]
                if not machine and is_subagent_transcript(session_id, brain_dir=brain_dir):
                    continue
                if not watermark or watermark[0] != session_id:
                    meta = (latest_msg or {}).get("meta") or {}
                    prev_step = self.storage.get_latest_step_for_session(channel_id, session_id)
                    if (
                        latest_msg
                        and meta.get("conversation_id") == session_id
                        and isinstance(meta.get("step_index"), int)
                        and meta["step_index"] >= 0
                    ):
                        after_step = int(meta["step_index"])
                    elif prev_step >= 0:
                        after_step = prev_step
                    elif latest_msg and (latest_msg["status"] == "error" or latest_msg["sender"] == "user"):
                        last_user = self.storage.get_latest_channel_message(channel_id, sender="user")
                        matched_idx = await asyncio.to_thread(
                            find_matching_user_input_step,
                            session_id,
                            last_user["content"] if last_user else "",
                            brain_dir=brain_dir,
                            machine=machine,
                        )
                        if matched_idx >= 0:
                            after_step = matched_idx
                        else:
                            _, _, cur_max = await asyncio.to_thread(
                                get_latest_transcript_reply, session_id, brain_dir=brain_dir, machine=machine
                            )
                            after_step = cur_max
                    else:
                        _, _, cur_max = await asyncio.to_thread(
                            get_latest_transcript_reply, session_id, brain_dir=brain_dir, machine=machine
                        )
                        after_step = cur_max
                    self._herdr_last_step[pane_id] = (session_id, after_step)
                else:
                    after_step = watermark[1]

                reply_step, reply_text, _ = await asyncio.to_thread(
                    get_latest_transcript_reply,
                    session_id,
                    after_step=after_step,
                    brain_dir=brain_dir,
                    machine=machine,
                )
            else:
                omo_cwd = str(pane.get("cwd") or "")
                _, _, cur_max, session_id = await asyncio.to_thread(get_latest_omo_reply, omo_cwd)
                if not session_id:
                    continue
                if not watermark or watermark[0] != session_id:
                    meta = (latest_msg or {}).get("meta") or {}
                    prev_step = self.storage.get_latest_step_for_session(channel_id, session_id)
                    if (
                        latest_msg
                        and meta.get("conversation_id") == session_id
                        and isinstance(meta.get("step_index"), int)
                        and meta["step_index"] >= 0
                    ):
                        after_step = int(meta["step_index"])
                    elif prev_step >= 0:
                        after_step = prev_step
                    else:
                        after_step = cur_max
                    self._herdr_last_step[pane_id] = (session_id, after_step)
                else:
                    after_step = watermark[1]

                reply_step, reply_text, _cur_line, _sid = await asyncio.to_thread(
                    get_latest_omo_reply, omo_cwd, after_step=after_step
                )
            if reply_step > after_step and reply_text:
                self._herdr_last_step[pane_id] = (session_id, reply_step)
                if self.storage.has_message_for_transcript_step(channel_id, session_id, reply_step) or (
                    latest_msg
                    and latest_msg["status"] == "done"
                    and _normalize_reply_for_dedupe(latest_msg["content"]) == _normalize_reply_for_dedupe(reply_text)
                ):
                    continue

                is_recoverable = bool(
                    latest_msg
                    and latest_msg["sender"] != "user"
                    and latest_msg["status"] == "error"
                    and (
                        latest_msg["meta"].get("timed_out")
                        or latest_msg["content"].startswith("[중단]")
                        or latest_msg["content"].startswith("[오류]")
                    )
                )
                if is_recoverable:
                    updated = self.storage.update_message(
                        latest_msg["id"],
                        content=reply_text,
                        status="done",
                        meta={
                            "pane_id": pane_id,
                            "conversation_id": session_id,
                            "step_index": reply_step,
                            "recovered": True,
                        },
                    )
                    if updated:
                        await self.ws.broadcast("message_updated", updated)
                    await send_notifications(settings, f"{pane['display_name']} 완료 (자동 복구)", reply_text[:120])
                else:
                    created = self.storage.add_message(
                        channel_id,
                        pane["display_name"],
                        "user",
                        "herdr_sync",
                        reply_text,
                        status="done",
                        meta={
                            "pane_id": pane_id,
                            "conversation_id": session_id,
                            "step_index": reply_step,
                        },
                    )
                    await self.ws.broadcast("message_created", created)
                    await send_notifications(settings, f"{pane['display_name']} 새 응답", reply_text[:120])
                synced_count += 1

        return synced_count

    async def _herdr_watcher_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                panes = await asyncio.to_thread(list_herdr_agents)
                await self.sync_herdr_transcript_replies(panes)
                sig = json.dumps(
                    [
                        (
                            p["pane_id"],
                            p.get("agent", ""),
                            p["agent_status"],
                            p["task_title"],
                            p.get("model", ""),
                            p["session_id"],
                            p.get("tab_label", ""),
                            p.get("tab_order", 0),
                            p.get("pane_order", 0),
                            p.get("task_steps"),
                            (p.get("pending_question") or {}).get("prompt_id")
                            or (p.get("pending_question") or {}).get("step_index"),
                        )
                        for p in panes
                    ],
                    ensure_ascii=False,
                )
                if sig != self._last_herdr_sig:
                    first = self._last_herdr_sig == ""
                    self._last_herdr_sig = sig
                    if not first:
                        await self.ws.broadcast("herdr_updated", {"panes": panes})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("HerdrWatcher tick error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def _git_watcher_loop(self) -> None:
        while not self._stop_event.is_set():
            settings = self.store.get_settings()
            interval = max(3, int(settings.get("git_poll_seconds", 8)))
            repo = settings.get("shared_git_repo", "")
            try:
                if repo and Path(repo).exists():
                    rem = await async_get_remote_head_sha(repo)
                    sha = rem.get("sha", "")
                    if sha and sha != self._last_remote_sha:
                        self._last_remote_sha = sha
                        sync_res = await async_sync_repo(repo)
                        if sync_res.get("ok"):
                            await self.process_inbox_changes(trigger_source="git_relay")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("GitWatcher tick error: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def process_inbox_changes(
        self,
        trigger_source: str = "git_relay",
        *,
        allow_relay: bool = True,
    ) -> dict[str, Any]:
        settings = self.store.get_settings()
        repo = settings.get("shared_git_repo", "")
        scanned = scan_inbox(repo)
        seen = self.storage.get_seen_inbox()
        triggered_relays: list[dict[str, Any]] = []

        for item in scanned["items"]:
            fkey = item["file_key"]
            prev = seen.get(fkey)
            self.storage.mark_inbox_seen(fkey, item["state"])

            # Ingest replies addressed to `user` into chat history
            if (
                (item.get("to") == "user" or item.get("inbox_owner") == "user")
                and item.get("from") not in ("", "user")
                and not self.storage.has_message_for_rel_path(item["rel_path"])
            ):
                sender_matches = self.store.find_by_inbox_id(item["from"])
                channel_id = sender_matches[0]["id"] if sender_matches else item["from"]
                body_text = item.get("body") or item.get("preview") or item["title"]
                res_msg = self.storage.add_message(
                    channel_id,
                    item["from"],
                    "user",
                    "git_res",
                    body_text,
                    status="done",
                    meta={
                        "rel_path": item["rel_path"],
                        "title": item["title"],
                        "model": item.get("model", ""),
                        "state": item.get("state", ""),
                    },
                )
                await self.ws.broadcast("message_created", res_msg)
                if trigger_source != "startup":
                    await send_notifications(settings, f"{item['from']} 회신 도착", body_text[:120])

        commits = get_recent_commits(repo, limit=15) if repo else []
        await self.ws.broadcast("inbox_updated", {"inbox": scanned, "commits": commits})
        return {"inbox": scanned, "relays": triggered_relays}

    async def wake_agent(
        self,
        agent_id: str,
        *,
        file_path: str = "",
        trigger_source: str = "manual",
        summary: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        agent = self.store.get_agent(agent_id)
        if not agent:
            return {"ok": False, "error": f"Unknown agent: {agent_id}"}
        if agent.get("driver") == "local_agy" and agent.get("herdr_match"):
            prompt = (
                f"[지휘실 초인종] `{file_path}` 확인하고 처리해줘."
                if file_path
                else "[지휘실 초인종] 새 작업 요청 확인해줘."
            )
            if summary:
                prompt += f" (요약: {summary[:100]})"
            if dry_run:
                return {"ok": True, "dry_run": True, "prompt": prompt}
            res = await run_herdr_agy_turn(prompt, match_text=agent["herdr_match"])
            status_label = "ok" if res.get("ok") else "error"
            self.agent_status[agent_id] = {
                "status": status_label,
                "last_checked": time.time(),
                "detail": res.get("error") or "초인종 완료",
            }
            return res
        return {"ok": False, "error": f"{agent_id}는 Herdr 초인종을 지원하지 않습니다."}

    def validate_attachments(self, raw_attachments: list[Any] | None) -> list[dict[str, Any]]:
        """Validate client-supplied attachment descriptors against allowed file roots."""
        validated: list[dict[str, Any]] = []
        for item in raw_attachments or []:
            if isinstance(item, str):
                raw_path = item
            elif isinstance(item, dict):
                raw_path = str(item.get("path") or "")
            else:
                continue
            if not raw_path.strip():
                continue
            try:
                resolved = resolve_safe_path(raw_path, roots=self.file_roots, must_exist=True)
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not resolved.is_file():
                continue
            kind, mime = classify_file(resolved)
            validated.append(
                {
                    "path": str(resolved),
                    "name": resolved.name,
                    "kind": kind,
                    "mime": mime,
                    "size": resolved.stat().st_size,
                    "raw_url": f"/api/files/raw?path={quote(str(resolved), safe='')}",
                }
            )
        return validated

    async def handle_send(self, payload: dict[str, Any]) -> dict[str, Any]:
        target_agent = (payload.get("target_agent") or "").strip()
        mode = (payload.get("mode") or "").strip()
        title = (payload.get("title") or "").strip()
        raw_content = (payload.get("content") or "").strip()
        conversation_id = (payload.get("conversation_id") or "").strip()
        dry_run = bool(payload.get("dry_run", False))
        broadcast_targets = payload.get("broadcast_targets") or []
        attachments = self.validate_attachments(payload.get("attachments"))

        if not raw_content and not attachments:
            raise HTTPException(status_code=400, detail="메시지 내용이나 첨부 파일을 입력해 주세요.")

        content = raw_content or "첨부한 자료 확인해줘"
        targets = [t for t in broadcast_targets if t] if broadcast_targets else [target_agent]
        if not targets:
            raise HTTPException(status_code=400, detail="대상 에이전트를 선택해 주세요.")

        dedupe_scope = f"send:{','.join(sorted(targets))}"
        dedupe_sig = f"{content}|" + ",".join(a["path"] for a in attachments)
        if not dry_run:
            dup = self.check_or_reserve_send(dedupe_scope, dedupe_sig)
            if dup is not None:
                return dup

        results: list[dict[str, Any]] = []
        for aid in targets:
            ag = self.store.get_agent(aid)
            if not ag:
                results.append({"agent_id": aid, "ok": False, "error": "에이전트를 찾을 수 없습니다."})
                continue
            use_mode = mode or ag.get("default_mode", "direct")
            if len(targets) > 1:
                use_mode = ag.get("default_mode", "direct")

            res = await self._dispatch_single(
                ag,
                use_mode=use_mode,
                title=title or content[:20],
                content=content,
                attachments=attachments,
                conversation_id=conversation_id,
                dry_run=dry_run,
            )
            results.append(res)

        out = {"ok": all(r.get("ok", False) for r in results), "results": results}
        if not dry_run:
            if out["ok"]:
                self.update_recent_send(dedupe_scope, dedupe_sig, out)
            else:
                self.release_recent_send(dedupe_scope, dedupe_sig)
        return out

    async def _dispatch_single(
        self,
        agent: dict[str, Any],
        *,
        use_mode: str,
        title: str,
        content: str,
        attachments: list[dict[str, Any]] | None = None,
        conversation_id: str,
        dry_run: bool,
    ) -> dict[str, Any]:
        aid = agent["id"]
        driver = agent["driver"]
        settings = self.store.get_settings()
        repo = settings.get("shared_git_repo", "")
        valid_atts = attachments or []

        user_meta: dict[str, Any] = {"title": title, "dry_run": dry_run}
        if valid_atts:
            user_meta["attachments"] = valid_atts

        user_msg = self.storage.add_message(
            aid,
            "user",
            aid,
            use_mode,
            content,
            status="sending" if driver == "local_agy" else "done",
            meta=user_meta,
        )
        await self.ws.broadcast("message_created", user_msg)

        if driver == "local_agy":
            if dry_run:
                return {"agent_id": aid, "ok": True, "dry_run": True, "message_id": user_msg["id"]}
            delivery_prompt = content
            if valid_atts:
                delivery_prompt += "\n[첨부 파일: " + ", ".join(a["path"] for a in valid_atts) + "]"
            reply_msg = self.storage.add_message(
                aid,
                aid,
                "user",
                "direct",
                "응답 생성 중...",
                status="streaming",
                meta={"reply_to": user_msg["id"]},
            )
            await self.ws.broadcast("message_created", reply_msg)
            self.track_task(
                self._run_agy_background(
                    agent,
                    content=delivery_prompt,
                    user_msg_id=user_msg["id"],
                    reply_msg_id=reply_msg["id"],
                    conversation_id=conversation_id,
                )
            )
            return {"agent_id": aid, "ok": True, "streaming": True, "reply_msg_id": reply_msg["id"]}

        if driver in {"muse_ws", "pickle_sse"}:
            if dry_run:
                return {"agent_id": aid, "ok": True, "dry_run": True, "message_id": user_msg["id"]}
            reply_msg = self.storage.add_message(
                aid,
                aid,
                "user",
                "direct",
                "응답 생성 중...",
                status="streaming",
                meta={"reply_to": user_msg["id"], "driver": driver},
            )
            await self.ws.broadcast("message_created", reply_msg)
            self.track_task(
                self._run_web_direct_background(
                    agent,
                    content=content,
                    reply_msg_id=reply_msg["id"],
                )
            )
            return {"agent_id": aid, "ok": True, "streaming": True, "reply_msg_id": reply_msg["id"]}

        if driver == "git_poll":
            git_res = await async_create_and_push_request(
                repo,
                agent.get("inbox_id", aid),
                title,
                content,
                attachment_paths=[a["path"] for a in valid_atts],
                dry_run=dry_run,
            )
            if not git_res.get("ok"):
                err_msg = self.storage.add_message(aid, "system", aid, use_mode, f"Git 전송 실패: {git_res.get('error')}", status="error")
                await self.ws.broadcast("message_created", err_msg)
                return {"agent_id": aid, "ok": False, "error": git_res.get("error")}

            if not dry_run:
                self.storage.mark_inbox_seen(git_res["rel_path"], "open", git_res.get("sha", ""))
                scanned = scan_inbox(repo)
                commits = get_recent_commits(repo, limit=15)
                await self.ws.broadcast("inbox_updated", {"inbox": scanned, "commits": commits})

            sys_note = self.storage.add_message(
                aid,
                "system",
                aid,
                use_mode,
                f"전달함 등록 완료 (`{git_res['rel_path']}`)" + (" [dry-run]" if dry_run else f" · {agent.get('poll_interval_min', 5)}분 주기 감시 대기"),
                status="done",
                meta={"rel_path": git_res["rel_path"]},
            )
            await self.ws.broadcast("message_created", sys_note)
            return {"agent_id": aid, "ok": True, **git_res}

        return {"agent_id": aid, "ok": False, "error": f"Unsupported driver: {driver}"}

    async def _run_web_direct_background(
        self,
        agent: dict[str, Any],
        *,
        content: str,
        reply_msg_id: int,
    ) -> None:
        aid = agent["id"]
        drv = self.pickle if agent.get("driver") == "pickle_sse" else self.muse_ws
        try:
            res = await drv.send_prompt(agent, content, wait_reply=True)
            ok = bool(res.get("ok"))
            reply_txt = str(res.get("reply") or "").strip() if ok else f"[오류] {res.get('error') or '응답 실패'}"
            if ok and not reply_txt:
                reply_txt = "(빈 응답)"
            updated = self.storage.update_message(
                reply_msg_id,
                content=reply_txt,
                status="done" if ok else "error",
            )
            if updated:
                await self.ws.broadcast("message_updated", updated)
        except Exception as exc:
            updated = self.storage.update_message(
                reply_msg_id,
                content=f"[오류] {exc}",
                status="error",
            )
            if updated:
                await self.ws.broadcast("message_updated", updated)

    async def _run_agy_background(
        self,
        agent: dict[str, Any],
        *,
        content: str,
        user_msg_id: int,
        reply_msg_id: int,
        conversation_id: str,
    ) -> None:
        aid = agent["id"]
        acc: list[str] = []

        async def _on_ev(ev: dict[str, Any]) -> None:
            if ev.get("text"):
                if ev.get("kind") == "full":
                    full_text = ev["text"]
                else:
                    acc.append(ev["text"])
                    full_text = "".join(acc)
                await self.ws.broadcast(
                    "agy_stream",
                    {
                        "channel_id": aid,
                        "message_id": reply_msg_id,
                        "text": full_text,
                        "conversation_id": ev.get("conversation_id", ""),
                    },
                )

        herdr_match = (agent.get("herdr_match") or "").strip()
        if herdr_match:
            res = await run_herdr_agy_turn(
                content,
                match_text=herdr_match,
                on_event=_on_ev,
            )
        else:
            default_cwd = os.environ.get("ACC_WORKSPACE_DIR") or str(Path.home())
            res = await run_agy_turn(
                content,
                cwd=agent.get("cwd") or default_cwd,
                conversation_id=conversation_id or None,
                model=agent.get("model") or None,
                on_event=_on_ev,
            )
        self.storage.update_message(user_msg_id, status="done" if res.get("ok") else "error")
        final_text = res.get("text") if res.get("ok") else f"[오류] {res.get('error')}"
        updated = self.storage.update_message(
            reply_msg_id,
            content=final_text or "(빈 응답)",
            status="done" if res.get("ok") else "error",
            meta={"conversation_id": res.get("conversation_id", ""), "duration_ms": res.get("duration_ms", 0)},
        )
        if updated:
            await self.ws.broadcast("message_updated", updated)
        await send_notifications(self.store.get_settings(), f"{agent['name']} 완료", (final_text or "")[:120])


def create_app(
    *,
    base_dir: Path | None = None,
    config_path: Path | None = None,
    db_path: Path | None = None,
    file_roots: dict[str, Path] | None = None,
    enable_watcher: bool = True,
) -> FastAPI:
    root = base_dir or Path(__file__).resolve().parent.parent
    runtime = HubRuntime(
        base_dir=root,
        config_path=config_path or (root / "config" / "agents.json"),
        db_path=db_path or (root / "data" / "hub.db"),
        file_roots=file_roots,
        enable_watcher=enable_watcher,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(title="Agent Command Center", lifespan=lifespan)
    app.state.runtime = runtime

    @app.middleware("http")
    async def ip_guard(request: Request, call_next):
        client_host = request.client.host if request.client else None
        if not is_allowed_ip(client_host):
            return JSONResponse({"detail": "Forbidden IP"}, status_code=403)
        return await call_next(request)

    frontend_dir = root / "frontend"
    if frontend_dir.exists():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

    @app.get("/")
    async def index():
        idx = frontend_dir / "index.html"
        if not idx.exists():
            raise HTTPException(status_code=404, detail="Frontend missing")
        return FileResponse(str(idx), headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest")
    async def pwa_manifest():
        mf = frontend_dir / "manifest.webmanifest"
        if not mf.exists():
            raise HTTPException(status_code=404, detail="Manifest missing")
        return FileResponse(
            str(mf),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js")
    async def pwa_sw():
        sw = frontend_dir / "sw.js"
        if not sw.exists():
            raise HTTPException(status_code=404, detail="Service worker missing")
        return FileResponse(
            str(sw),
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/apple-touch-icon.png")
    async def pwa_apple_icon():
        icon = frontend_dir / "icons" / "apple-touch-icon.png"
        if not icon.exists():
            raise HTTPException(status_code=404, detail="Icon missing")
        return FileResponse(str(icon), media_type="image/png")

    @app.get("/favicon.ico")
    async def pwa_favicon():
        icon = frontend_dir / "icons" / "icon-192.png"
        if not icon.exists():
            raise HTTPException(status_code=404, detail="Favicon missing")
        return FileResponse(str(icon), media_type="image/png")

    @app.get("/api/bootstrap")
    async def api_bootstrap():
        def _collect_sync() -> dict[str, Any]:
            cfg = runtime.store.get_all()
            repo = cfg["settings"].get("shared_git_repo", "")
            inbox = scan_inbox(repo) if repo and Path(repo).exists() else {"items": [], "counts": {"open": 0, "wip": 0, "hold": 0, "done": 0}}
            commits = get_recent_commits(repo, limit=20) if repo and Path(repo).exists() else []
            rooms = runtime.storage.list_group_rooms()
            pickle_sessions = {
                a["id"]: runtime.pickle.session_info(a["id"])
                for a in cfg["agents"]
                if a.get("driver") == "pickle_sse" or a.get("id") in {"cherry", "macaron", "jelly"}
            }
            return {
                "settings": cfg["settings"],
                "agents": cfg["agents"],
                "workspaces": cfg.get("workspaces") or {"tabs": [], "active_id": ""},
                "rooms": rooms,
                "room_statuses": {r["id"]: runtime.group_rooms.get_room_status(r["id"]) for r in rooms},
                "pickle_sessions": pickle_sessions,
                "agent_status": runtime.agent_status,
                "inbox": inbox,
                "commits": commits,
                "messages": runtime.storage.list_messages(None, limit=150),
                "wake_logs": runtime.storage.list_wake_logs(limit=40),
                "agy_processes": list_running_agy_processes(),
                "herdr_panes": list_herdr_agents(),
            }

        return await asyncio.to_thread(_collect_sync)

    @app.post("/api/agents")
    async def api_create_agent(payload: dict[str, Any]):
        try:
            agent = runtime.store.upsert_agent(payload, create_only=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await runtime.ws.broadcast("agents_updated", {"agents": runtime.store.list_agents()})
        return {"ok": True, "agent": agent}

    @app.put("/api/agents/{agent_id}")
    async def api_update_agent(agent_id: str, payload: dict[str, Any]):
        try:
            agent = runtime.store.upsert_agent(payload, agent_id=agent_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await runtime.ws.broadcast("agents_updated", {"agents": runtime.store.list_agents()})
        return {"ok": True, "agent": agent}

    @app.delete("/api/agents/{agent_id}")
    async def api_delete_agent(agent_id: str):
        deleted = runtime.store.delete_agent(agent_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Agent not found")
        await runtime.ws.broadcast("agents_updated", {"agents": runtime.store.list_agents()})
        return {"ok": True}

    @app.put("/api/settings")
    async def api_update_settings(payload: dict[str, Any]):
        updated = runtime.store.update_settings(payload)
        return {"ok": True, "settings": updated}

    @app.put("/api/workspaces")
    async def api_update_workspaces(payload: dict[str, Any]):
        saved = runtime.store.save_workspaces(payload)
        await runtime.ws.broadcast("workspaces_updated", saved)
        return {"ok": True, "workspaces": saved}

    @app.get("/api/messages/{channel_id}")
    async def api_messages(channel_id: str, limit: int = Query(100, ge=1, le=500)):
        return {"messages": runtime.storage.list_messages(channel_id, limit=limit)}

    @app.post("/api/send")
    async def api_send(payload: dict[str, Any]):
        return await runtime.handle_send(payload)

    @app.post("/api/voice/transcribe")
    async def api_voice_transcribe(payload: dict[str, Any]):
        try:
            audio, mime = decode_audio(payload)
            text = await asyncio.to_thread(transcribe_sync, audio, mime)
        except VoiceError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc))
        return {"ok": True, "text": text}

    @app.post("/api/agents/{agent_id}/wake")
    async def api_wake_agent(agent_id: str, payload: dict[str, Any] | None = None):
        body = payload or {}
        return await runtime.wake_agent(
            agent_id,
            file_path=body.get("file_path", ""),
            trigger_source="manual",
            summary=body.get("summary", ""),
            dry_run=bool(body.get("dry_run", False)),
        )

    @app.post("/api/agents/{agent_id}/health")
    async def api_agent_health(agent_id: str):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        drv = ag["driver"]
        if drv == "local_agy":
            def _check_local_agy() -> dict[str, Any]:
                out = check_agy_binary(ag.get("herdr_match", ""))
                out["processes"] = len(list_running_agy_processes())
                return out

            res = await asyncio.to_thread(_check_local_agy)
        elif drv == "muse_ws":
            res = await runtime.muse_ws.health_check(ag)
        elif drv == "pickle_sse":
            res = await runtime.pickle.health_check(agent_id)
        else:
            repo = runtime.store.get_settings().get("shared_git_repo", "")
            rem = await async_get_remote_head_sha(repo)
            res = {"ok": bool(rem.get("ok")), "sha": rem.get("sha", ""), "error": rem.get("error", "")}
        runtime.agent_status[agent_id] = {
            "status": "ok" if res.get("ok") else "error",
            "last_checked": time.time(),
            "detail": res.get("error") or ("정상" if res.get("ok") else ""),
        }
        return {"agent_id": agent_id, **res}

    @app.post("/api/agents/{agent_id}/muse-auth-export")
    async def api_muse_auth_export(agent_id: str, payload: dict[str, Any] | None = None):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        body = payload or {}
        profile_id = str(body.get("profile_id") or ag.get("profile_id") or "").strip()
        res = await runtime.muse_ws.export_and_verify(ag, profile_id)
        status_label = "auth_required" if res.get("auth_required") else ("ok" if res.get("ok") else "error")
        status_entry = {
            "status": status_label,
            "last_checked": time.time(),
            "detail": res.get("error") or ("정상" if res.get("ok") else ""),
        }
        runtime.agent_status[agent_id] = status_entry
        await runtime.ws.broadcast("agent_status", {"agent_id": agent_id, **status_entry})
        return {"agent_id": agent_id, **res}

    @app.post("/api/agents/{agent_id}/sync-web")
    async def api_agent_sync_web(agent_id: str, limit: int = Query(20, ge=1, le=50)):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        drv = ag.get("driver")
        if drv == "muse_ws":
            res = await runtime.muse_ws.sync_history(ag, limit=limit)
        elif drv == "pickle_sse":
            res = await runtime.pickle.sync_history(ag, limit=limit)
        else:
            raise HTTPException(status_code=400, detail="웹/실시간 드라이버 에이전트만 동기화할 수 있습니다.")
        return {"agent_id": agent_id, **res}

    # --- Pickle Passkey QR & Session Routes ---

    @app.get("/api/pickle/{agent_id}/status")
    async def api_pickle_status(agent_id: str):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        return {
            "ok": True,
            "agent_id": agent_id,
            "session": runtime.pickle.session_info(agent_id),
            "passkey": runtime.pickle.get_passkey_status(agent_id),
        }

    @app.post("/api/pickle/{agent_id}/passkey/start")
    async def api_pickle_passkey_start(agent_id: str):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")

        async def _on_update(aid: str, job: dict[str, Any]) -> None:
            await runtime.ws.broadcast(
                "pickle_login_updated",
                {"agent_id": aid, "passkey": job, "session": runtime.pickle.session_info(aid)},
            )

        async def _on_complete(aid: str, info: dict[str, Any]) -> None:
            cur = runtime.store.get_agent(aid)
            if cur and cur.get("driver") != "pickle_sse":
                runtime.store.upsert_agent({**cur, "driver": "pickle_sse", "default_mode": "direct"})
            runtime.agent_status[aid] = {"status": "ok", "last_checked": time.time(), "detail": "피클 실시간 연결됨"}
            await runtime.ws.broadcast("agents_updated", {"agents": runtime.store.list_agents()})
            await runtime.ws.broadcast(
                "pickle_login_updated",
                {"agent_id": aid, "passkey": runtime.pickle.get_passkey_status(aid), "session": info},
            )

        job = await runtime.pickle.start_passkey_login(agent_id, on_update=_on_update, on_complete=_on_complete)
        return {
            "ok": True,
            "agent_id": agent_id,
            "passkey": job,
            "session": runtime.pickle.session_info(agent_id),
        }

    @app.post("/api/pickle/{agent_id}/passkey/cancel")
    async def api_pickle_passkey_cancel(agent_id: str):
        res = await runtime.pickle.cancel_passkey_login(agent_id)
        await runtime.ws.broadcast(
            "pickle_login_updated",
            {"agent_id": agent_id, "passkey": runtime.pickle.get_passkey_status(agent_id), "session": runtime.pickle.session_info(agent_id)},
        )
        return res

    @app.post("/api/pickle/{agent_id}/logout")
    async def api_pickle_logout(agent_id: str):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        await runtime.pickle.cancel_passkey_login(agent_id)
        runtime.pickle.logout(agent_id)
        if ag.get("driver") == "pickle_sse":
            runtime.store.upsert_agent({**ag, "driver": "git_poll", "default_mode": "git_only"})
            await runtime.ws.broadcast("agents_updated", {"agents": runtime.store.list_agents()})
        info = runtime.pickle.session_info(agent_id)
        await runtime.ws.broadcast("pickle_login_updated", {"agent_id": agent_id, "session": info})
        return {"ok": True, "agent_id": agent_id, "session": info}

    @app.get("/api/pickle/{agent_id}/attachment")
    async def api_pickle_attachment(
        agent_id: str,
        path: str = Query(..., min_length=1),
        thumb: bool = Query(False),
    ):
        ag = runtime.store.get_agent(agent_id)
        if not ag:
            raise HTTPException(status_code=404, detail="Agent not found")
        try:
            data, content_type = await runtime.pickle.fetch_attachment(agent_id, path, thumbnail=thumb)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"피클 이미지 조회 실패: {exc}")
        return Response(
            content=data,
            media_type=content_type or "application/octet-stream",
            headers={"Cache-Control": "private, max-age=3600"},
        )

    # --- Group Rooms (Multi-Bot Chat) ---

    @app.get("/api/rooms")
    async def api_list_rooms():
        rooms = runtime.storage.list_group_rooms()
        return {
            "ok": True,
            "rooms": rooms,
            "statuses": {r["id"]: runtime.group_rooms.get_room_status(r["id"]) for r in rooms},
        }

    @app.post("/api/rooms")
    async def api_create_room(payload: dict[str, Any]):
        name = str(payload.get("name") or "").strip()
        members = normalize_room_members(payload.get("members") or [])
        if not name:
            raise HTTPException(status_code=400, detail="단톡방 이름을 입력해 주세요.")
        if not members:
            raise HTTPException(status_code=400, detail="최소 1명 이상의 봇을 초대해 주세요.")
        room = runtime.storage.create_group_room(
            name,
            members,
            topic=str(payload.get("topic") or ""),
            mode=str(payload.get("mode") or "mention"),
            max_rounds=int(payload.get("max_rounds") or 2),
        )
        await runtime.ws.broadcast("rooms_updated", {"rooms": runtime.storage.list_group_rooms()})
        return {"ok": True, "room": room}

    @app.patch("/api/rooms/{room_id}")
    async def api_update_room(room_id: str, payload: dict[str, Any]):
        members = normalize_room_members(payload["members"]) if "members" in payload else None
        if members is not None and not members:
            raise HTTPException(status_code=400, detail="최소 1명 이상의 봇을 초대해 주세요.")
        try:
            room = runtime.storage.update_group_room(
                room_id,
                name=payload.get("name"),
                members=members,
                topic=payload.get("topic"),
                mode=payload.get("mode"),
                max_rounds=payload.get("max_rounds"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not room:
            raise HTTPException(status_code=404, detail="단톡방을 찾을 수 없습니다.")
        await runtime.ws.broadcast("rooms_updated", {"rooms": runtime.storage.list_group_rooms()})
        return {"ok": True, "room": room}

    @app.delete("/api/rooms/{room_id}")
    async def api_delete_room(room_id: str):
        await runtime.group_rooms.stop_room(room_id)
        deleted = runtime.storage.delete_group_room(room_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="단톡방을 찾을 수 없습니다.")
        await runtime.ws.broadcast("rooms_updated", {"rooms": runtime.storage.list_group_rooms()})
        return {"ok": True, "room_id": room_id}

    @app.post("/api/rooms/{room_id}/send")
    async def api_send_room(room_id: str, payload: dict[str, Any]):
        content = str(payload.get("content") or "").strip()
        attachments = runtime.validate_attachments(payload.get("attachments"))
        if not content and not attachments:
            raise HTTPException(status_code=400, detail="메시지를 입력해 주세요.")
        res = await runtime.group_rooms.send_message(room_id, content or "첨부 파일 확인해줘", attachments=attachments)
        if not res.get("ok"):
            raise HTTPException(status_code=int(res.get("status_code") or 400), detail=res.get("error") or "전송 실패")
        return res

    @app.post("/api/rooms/{room_id}/stop")
    async def api_stop_room(room_id: str):
        return await runtime.group_rooms.stop_room(room_id)

    @app.post("/api/rooms/{room_id}/clear")
    async def api_clear_room(room_id: str):
        res = await runtime.group_rooms.clear_room(room_id)
        if not res.get("ok"):
            raise HTTPException(status_code=int(res.get("status_code") or 400), detail=res.get("error") or "초기화 실패")
        return res

    @app.post("/api/rooms/{room_id}/post")
    async def api_post_room(room_id: str, payload: dict[str, Any]):
        content = str(payload.get("content") or "").strip()
        attachments = runtime.validate_attachments(payload.get("attachments"))
        if not content and not attachments:
            raise HTTPException(status_code=400, detail="게시할 내용을 입력해 주세요.")
        raw_trigger = payload.get("trigger_replies")
        trigger_replies = None if raw_trigger is None else bool(raw_trigger)
        res = await runtime.group_rooms.post_as_member(
            room_id,
            content or "첨부 파일 공유",
            sender_key=str(payload.get("sender_key") or "").strip(),
            sender_label=str(payload.get("sender_label") or "").strip(),
            sender_color=str(payload.get("sender_color") or "").strip(),
            trigger_replies=trigger_replies,
            attachments=attachments,
            source_channel=str(payload.get("source_channel") or "").strip(),
        )
        if not res.get("ok"):
            raise HTTPException(status_code=int(res.get("status_code") or 400), detail=res.get("error") or "게시 실패")
        return res

    @app.post("/api/herdr/panes/{pane_id}/effort")
    async def api_herdr_effort(pane_id: str, payload: dict[str, Any]):
        level = str(payload.get("effort") or payload.get("level") or "").strip().lower()
        if not level:
            raise HTTPException(status_code=400, detail="변경할 effort 단계를 지정해 주세요.")
        res = await set_herdr_pane_effort(pane_id, level)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error") or "Effort 변경 실패")
        fresh_panes = await asyncio.to_thread(list_herdr_agents)
        await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
        return {**res, "panes": fresh_panes}

    @app.get("/api/herdr/panes")
    async def api_herdr_panes():
        return {"panes": await asyncio.to_thread(list_herdr_agents)}

    @app.get("/api/herdr/panes/{pane_id}/history")
    async def api_herdr_history(pane_id: str, limit: int = Query(30, ge=5, le=100)):
        pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
        if not pane:
            raise HTTPException(status_code=404, detail=f"Herdr `{pane_id}` 팬을 찾지 못했습니다.")

        session_id = pane.get("session_id", "")
        if pane.get("agent") == "agy" and session_id:
            machine = pane.get("machine", "")
            messages = await asyncio.to_thread(
                read_transcript_history,
                session_id,
                pane_id,
                pane["display_name"],
                limit=limit,
                machine=machine,
            )
            pending_question = None
            if pane.get("agent_status") == "blocked":
                pending_question = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
            if pending_question is None:
                pending_question = await asyncio.to_thread(
                    detect_pending_ask_question,
                    session_id,
                    machine=machine,
                )
            task_steps = (
                await asyncio.to_thread(detect_active_task_steps, session_id, machine=machine)
                if pane.get("agent_status") not in {"idle", "done"}
                else None
            )
            live_tail = ""
            if pane.get("agent_status") == "working":
                scr = await asyncio.to_thread(read_herdr_pane, pane_id, 45)
                if scr.get("ok"):
                    live_tail = "\n".join((scr.get("text") or "").splitlines()[-14:]).strip()
            raw_status = pane.get("agent_status", "idle")
            agent_status = "needs_input" if (pending_question and raw_status != "blocked") else raw_status
            return {
                "ok": True,
                "pane_id": pane_id,
                "kind": "transcript",
                "agent_status": agent_status,
                "messages": messages,
                "live_tail": live_tail,
                "pending_question": pending_question,
                "task_steps": task_steps,
            }

        if pane.get("agent") == "pi" and pane.get("cwd") and not pane.get("machine"):
            _, messages = await asyncio.to_thread(
                read_omo_transcript_history,
                str(pane["cwd"]),
                pane_id,
                pane["display_name"],
                limit=limit,
            )
            if messages:
                pending_question = None
                if pane.get("agent_status") == "blocked":
                    pending_question = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
                live_tail = ""
                if pane.get("agent_status") == "working":
                    scr = await asyncio.to_thread(read_herdr_pane, pane_id, 45)
                    if scr.get("ok"):
                        live_tail = "\n".join((scr.get("text") or "").splitlines()[-14:]).strip()
                raw_status = pane.get("agent_status", "idle")
                agent_status = "needs_input" if (pending_question and raw_status != "blocked") else raw_status
                return {
                    "ok": True,
                    "pane_id": pane_id,
                    "kind": "transcript",
                    "agent_status": agent_status,
                    "messages": messages,
                    "live_tail": live_tail,
                    "pending_question": pending_question,
                    "task_steps": None,
                }

        scr = await asyncio.to_thread(read_herdr_pane, pane_id, 140)
        pq = pane.get("pending_question")
        if pq is None and pane.get("agent") == "agy" and pane.get("agent_status") == "blocked":
            pq = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
        return {
            "ok": True,
            "pane_id": pane_id,
            "kind": "screen",
            "agent_status": pane.get("agent_status", "idle"),
            "messages": [],
            "screen_text": scr.get("text", "") if scr.get("ok") else "",
            "pending_question": pq,
            "task_steps": pane.get("task_steps"),
        }

    @app.get("/api/herdr/panes/{pane_id}/screen")
    async def api_herdr_screen(pane_id: str, lines: int = Query(500, ge=20, le=2000)):
        res = await asyncio.to_thread(read_herdr_pane, pane_id, lines)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error"))
        return res

    @app.post("/api/herdr/panes/{pane_id}/keys")
    async def api_herdr_keys(pane_id: str, payload: dict[str, Any]):
        keys = payload.get("keys") or []
        if any(str(k).strip() in {"Escape", "Ctrl+c"} for k in keys):
            mark_herdr_pane_interrupted(pane_id)
        res = await asyncio.to_thread(send_herdr_keys, pane_id, keys)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        return res

    @app.post("/api/herdr/panes/{pane_id}/text")
    async def api_herdr_text(pane_id: str, payload: dict[str, Any]):
        text = str(payload.get("text") or "")
        submit = bool(payload.get("submit", False))
        res = await asyncio.to_thread(send_herdr_text, pane_id, text, submit=submit)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        return res

    @app.post("/api/herdr/panes/{pane_id}/interrupt")
    async def api_herdr_interrupt(pane_id: str):
        res = await asyncio.to_thread(interrupt_herdr_pane, pane_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        fresh_panes = await asyncio.to_thread(list_herdr_agents)
        await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
        return {**res, "panes": fresh_panes}

    @app.post("/api/herdr/panes/{pane_id}/switch-account")
    async def api_herdr_switch_account(pane_id: str, payload: dict[str, Any]):
        res = await switch_herdr_pane_account(pane_id, str(payload.get("account") or ""))
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        fresh_panes = await asyncio.to_thread(list_herdr_agents, bypass_remote_cache=True)
        await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
        return res

    @app.post("/api/herdr/panes/{pane_id}/answer-question")
    async def api_herdr_answer_question(pane_id: str, payload: dict[str, Any]):
        if payload.get("kind") == "approval" or "selected_index" in payload:
            res = await answer_herdr_approval(
                pane_id,
                int(payload.get("selected_index", 0)),
                default_index=int(payload.get("default_index", 0)),
            )
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=res.get("error"))
            if res.get("pending_question"):
                await runtime.ws.broadcast(
                    "herdr_question",
                    {"channel_id": f"herdr:{pane_id}", "pane_id": pane_id, "pending_question": res["pending_question"]},
                )
            elif not res.get("still_pending"):
                await runtime.ws.broadcast(
                    "herdr_question_cleared",
                    {"channel_id": f"herdr:{pane_id}", "pane_id": pane_id},
                )
            return res

        answers = payload.get("answers") or []
        questions = payload.get("questions") or None
        if not isinstance(answers, list) or not answers:
            raise HTTPException(status_code=400, detail="선택한 답변 목록이 비어 있습니다.")
        res = await answer_herdr_question(pane_id, answers, questions=questions)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("error"))
        if not res.get("still_pending"):
            await runtime.ws.broadcast(
                "herdr_question_cleared",
                {"channel_id": f"herdr:{pane_id}", "pane_id": pane_id},
            )
        return res

    @app.post("/api/herdr/panes/{pane_id}/slash")
    async def api_herdr_slash(pane_id: str, payload: dict[str, Any]):
        raw_command = (payload.get("command") or "").strip()
        base_cmd, arg = parse_slash_command(raw_command)
        if not base_cmd or base_cmd not in ALLOWED_SLASH_COMMANDS:
            raise HTTPException(
                status_code=400,
                detail=f"지원하지 않는 슬래시 명령입니다: {raw_command or '(없음)'}",
            )
        if pane_id in runtime._active_herdr_panes:
            raise HTTPException(status_code=409, detail="해당 터미널에서 다른 작업이 실행 중입니다.")

        pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
        if not pane:
            raise HTTPException(status_code=404, detail=f"Herdr `{pane_id}` 팬을 찾지 못했습니다.")
        agent_kind = pane.get("agent")
        if base_cmd not in get_allowed_slash_commands(agent_kind):
            raise HTTPException(status_code=400, detail=slash_unsupported_error(agent_kind, raw_command))
        if base_cmd == "/efforts" and arg and arg not in EFFORT_LEVEL_CHOICES:
            raise HTTPException(
                status_code=400,
                detail=f"지원하지 않는 effort 값입니다: {arg} (사용 가능: minimal, low, medium, high, xhigh, max)",
            )
        command = f"{base_cmd} {arg}".strip()

        if command == "/compact":
            if pane.get("agent_status") == "working":
                raise HTTPException(status_code=409, detail="현재 에이전트가 작업 중이라 슬래시 명령을 실행할 수 없습니다.")

            channel_id = f"herdr:{pane_id}"
            user_msg = runtime.storage.add_message(
                channel_id,
                "user",
                pane["display_name"],
                "herdr",
                command,
                status="done",
                meta={"pane_id": pane_id, "slash_command": command},
            )
            await runtime.ws.broadcast("message_created", user_msg)

            reply_msg = runtime.storage.add_message(
                channel_id,
                pane["display_name"],
                "user",
                "herdr",
                "대화 압축(컴팩트) 진행 중...",
                status="streaming",
                meta={"reply_to": user_msg["id"], "pane_id": pane_id, "slash_command": "/compact"},
            )
            await runtime.ws.broadcast("message_created", reply_msg)

            async def _run_compact_bg() -> None:
                try:
                    res = await run_herdr_slash_command(pane_id, "/compact")
                    if res.get("ok"):
                        final_text = (res.get("text") or "✅ 대화를 압축(컴팩트)했습니다.").strip()
                        final_status = "done"
                    else:
                        final_text = f"[오류] {res.get('error') or '컴팩트 실패'}"
                        final_status = "error"

                    msg_meta: dict[str, Any] = {
                        "reply_to": user_msg["id"],
                        "pane_id": pane_id,
                        "slash_command": "/compact",
                    }
                    conv_id = str(res.get("conversation_id") or "")
                    step_idx = int(res.get("step_index", -1))
                    if conv_id:
                        msg_meta["conversation_id"] = conv_id
                    if step_idx >= 0:
                        msg_meta["step_index"] = step_idx
                    if res.get("ok") and conv_id and step_idx >= 0:
                        runtime._herdr_last_step[pane_id] = (conv_id, step_idx)

                    updated = runtime.storage.update_message(
                        reply_msg["id"],
                        content=final_text,
                        status=final_status,
                        meta=msg_meta,
                    )
                    if updated:
                        await runtime.ws.broadcast("message_updated", updated)
                    fresh_panes = await asyncio.to_thread(list_herdr_agents)
                    await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
                except Exception as exc:
                    updated = runtime.storage.update_message(
                        reply_msg["id"],
                        content=f"[오류] 컴팩트 중 예외 발생: {exc}",
                        status="error",
                        meta={"reply_to": user_msg["id"], "pane_id": pane_id, "slash_command": "/compact"},
                    )
                    if updated:
                        await runtime.ws.broadcast("message_updated", updated)
                finally:
                    runtime.release_active_herdr_pane(pane_id)

            runtime.acquire_active_herdr_pane(pane_id)
            try:
                runtime.track_task(_run_compact_bg())
            except Exception:
                runtime.release_active_herdr_pane(pane_id)
                raise
            return {
                "ok": True,
                "pane_id": pane_id,
                "command": "/compact",
                "interactive": False,
                "queued": True,
                "reply_msg_id": reply_msg["id"],
            }

        res = await run_herdr_slash_command(pane_id, command)
        if not res.get("ok"):
            status_code = 409 if "작업 중" in (res.get("error") or "") else 400
            raise HTTPException(status_code=status_code, detail=res.get("error"))

        if not res.get("interactive"):
            channel_id = f"herdr:{pane_id}"
            user_msg = runtime.storage.add_message(
                channel_id,
                "user",
                pane["display_name"],
                "herdr",
                command,
                status="done",
                meta={"pane_id": pane_id, "slash_command": command},
            )
            await runtime.ws.broadcast("message_created", user_msg)

            body = (res.get("text") or res.get("screen_text") or "(출력 없음)").strip()
            reply_msg = runtime.storage.add_message(
                channel_id,
                pane["display_name"],
                "user",
                "herdr",
                body if base_cmd in {"/new", "/clear", "/efforts"} else f"```text\n{body}\n```",
                status="done",
                meta={"reply_to": user_msg["id"], "pane_id": pane_id, "slash_command": command},
            )
            await runtime.ws.broadcast("message_created", reply_msg)
            if base_cmd in {"/new", "/clear"} or (base_cmd == "/efforts" and arg):
                if base_cmd in {"/new", "/clear"}:
                    runtime._herdr_last_step.pop(pane_id, None)
                fresh_panes = await asyncio.to_thread(list_herdr_agents)
                await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
        return res

    @app.post("/api/herdr/panes/{pane_id}/send")
    async def api_herdr_send(pane_id: str, payload: dict[str, Any]):
        raw_content = (payload.get("content") or "").strip()
        attachments = runtime.validate_attachments(payload.get("attachments"))
        if not raw_content and not attachments:
            raise HTTPException(status_code=400, detail="메시지 내용이나 첨부 파일을 입력해 주세요.")
        slash_base, _ = parse_slash_command(raw_content)
        if not attachments and slash_base:
            return await api_herdr_slash(pane_id, {"command": raw_content})
        content = raw_content or "첨부한 자료 확인해줘"
        dedupe_scope = f"herdr:{pane_id}"
        dedupe_sig = f"{content}|" + ",".join(a["path"] for a in attachments)
        dup = runtime.check_or_reserve_send(dedupe_scope, dedupe_sig)
        if dup is not None:
            return dup

        pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
        if not pane:
            runtime.release_recent_send(dedupe_scope, dedupe_sig)
            raise HTTPException(status_code=404, detail=f"Herdr `{pane_id}` 팬을 찾지 못했습니다.")

        delivery_prompt = content
        if (
            not pane.get("machine")
            and re.search(r"단톡방|단톡|그룹방|그룹채팅|봇\s*회의실", content)
            and re.search(r"올려|게시|공유|전달|보내|토론|의견|나눠|물어|남겨|써", content)
        ):
            rooms = runtime.storage.list_group_rooms()
            if rooms:
                rooms_summary = ", ".join(f'{r["name"]}({r["id"]})' for r in rooms[:8])
                delivery_prompt += (
                    f'\n[ACC 단톡방 게시 도구: 현재 단톡방 {rooms_summary} · '
                    f'게시: acc-room post "<방이름>" "<내용>" --as herdr:{pane_id} '
                    f'(토론방은 자동 토론 시작, 조용히 올릴 때만 --no-trigger)]'
                )
        if attachments:
            machine = pane.get("machine", "")
            forwarded_paths: list[str] = []
            for a in attachments:
                if machine:
                    forwarded_paths.append(await asyncio.to_thread(upload_file_to_remote_machine, machine, a["path"]))
                else:
                    forwarded_paths.append(a["path"])
            delivery_prompt += "\n[첨부 파일: " + ", ".join(forwarded_paths) + "]"

        user_meta: dict[str, Any] = {"pane_id": pane_id}
        if attachments:
            user_meta["attachments"] = attachments

        channel_id = f"herdr:{pane_id}"
        user_msg = runtime.storage.add_message(
            channel_id,
            "user",
            pane["display_name"],
            "herdr",
            content,
            status="done",
            meta=user_meta,
        )
        await runtime.ws.broadcast("message_created", user_msg)

        is_busy = (pane_id in runtime._active_herdr_panes) or ((pane.get("raw_agent_status") or pane.get("agent_status")) == "working")
        initial_reply_text = "앞 작업 완료 후 전송 대기 중..." if is_busy else "응답 생성 중..."
        reply_msg = runtime.storage.add_message(
            channel_id,
            pane["display_name"],
            "user",
            "herdr",
            initial_reply_text,
            status="streaming",
            meta={"reply_to": user_msg["id"], "pane_id": pane_id},
        )
        await runtime.ws.broadcast("message_created", reply_msg)

        async def _run_pane_bg() -> None:
            try:
                async def _on_ev(ev: dict[str, Any]) -> None:
                    kind = ev.get("kind", "")
                    if kind == "live":
                        await runtime.ws.broadcast(
                            "agy_stream",
                            {
                                "channel_id": channel_id,
                                "message_id": reply_msg["id"],
                                "kind": "live",
                                "tool_label": ev.get("tool_label", ""),
                                "live_tail": ev.get("live_tail", ""),
                                "elapsed_sec": ev.get("elapsed_sec", 0),
                                "idle_sec": ev.get("idle_sec", 0),
                                "conversation_id": ev.get("conversation_id", ""),
                            },
                        )
                    elif kind == "ask_question":
                        await runtime.ws.broadcast(
                            "herdr_question",
                            {
                                "channel_id": channel_id,
                                "pane_id": pane_id,
                                "pending_question": ev.get("pending_question"),
                            },
                        )
                    elif kind == "ask_question_cleared":
                        await runtime.ws.broadcast(
                            "herdr_question_cleared",
                            {
                                "channel_id": channel_id,
                                "pane_id": pane_id,
                            },
                        )
                    elif kind == "task_steps":
                        await runtime.ws.broadcast(
                            "herdr_steps",
                            {
                                "channel_id": channel_id,
                                "pane_id": pane_id,
                                "task_steps": ev.get("task_steps"),
                            },
                        )
                    elif ev.get("text"):
                        await runtime.ws.broadcast(
                            "agy_stream",
                            {
                                "channel_id": channel_id,
                                "message_id": reply_msg["id"],
                                "kind": "full",
                                "text": ev["text"],
                                "conversation_id": ev.get("conversation_id", ""),
                            },
                        )

                settings = runtime.store.get_settings()
                idle_timeout = float(settings.get("herdr_idle_timeout", 300))
                max_timeout = float(settings.get("herdr_max_timeout", 3600))

                res = await run_herdr_pane_turn(
                    pane_id,
                    delivery_prompt,
                    on_event=_on_ev,
                    idle_timeout=idle_timeout,
                    max_timeout=max_timeout,
                )

                final_text = res.get("text") if res.get("ok") else f"[오류] {res.get('error')}"
                msg_meta: dict[str, Any] = {
                    "pane_id": pane_id,
                    "conversation_id": res.get("conversation_id", ""),
                    "duration_ms": res.get("duration_ms", 0),
                }
                if int(res.get("step_index", -1)) >= 0:
                    msg_meta["step_index"] = int(res["step_index"])
                if res.get("cancelled"):
                    msg_meta["cancelled"] = True
                if res.get("timed_out"):
                    msg_meta["timed_out"] = True
                    msg_meta["reason"] = res.get("reason", "timeout")

                if res.get("ok") and res.get("conversation_id") and int(res.get("step_index", -1)) >= 0:
                    runtime._herdr_last_step[pane_id] = (res["conversation_id"], int(res["step_index"]))
                elif res.get("timed_out") and res.get("conversation_id") and int(res.get("before_max_step", -1)) >= 0:
                    runtime._herdr_last_step[pane_id] = (res["conversation_id"], int(res["before_max_step"]))
                elif res.get("timed_out"):
                    runtime._herdr_last_step.pop(pane_id, None)

                updated = runtime.storage.update_message(
                    reply_msg["id"],
                    content=final_text or "(빈 응답)",
                    status="done" if res.get("ok") else "error",
                    meta=msg_meta,
                )
                if updated:
                    await runtime.ws.broadcast("message_updated", updated)
                if res.get("agent_started") or res.get("cancelled") or pane.get("agent") == "shell":
                    fresh_panes = await asyncio.to_thread(list_herdr_agents)
                    await runtime.ws.broadcast("herdr_updated", {"panes": fresh_panes})
                await send_notifications(
                    runtime.store.get_settings(),
                    f"{pane['display_name']} 중단됨" if res.get("cancelled") else f"{pane['display_name']} 완료",
                    (final_text or "")[:120],
                )
            finally:
                runtime.release_active_herdr_pane(pane_id)

        runtime.acquire_active_herdr_pane(pane_id)
        try:
            runtime.track_task(_run_pane_bg())
        except Exception:
            runtime.release_active_herdr_pane(pane_id)
            raise
        resp = {"ok": True, "pane_id": pane_id, "channel_id": channel_id, "reply_msg_id": reply_msg["id"]}
        runtime.update_recent_send(dedupe_scope, dedupe_sig, resp)
        return resp

    @app.post("/api/git/sync")
    async def api_git_sync():
        repo = runtime.store.get_settings().get("shared_git_repo", "")
        sync_res = await async_sync_repo(repo)
        if not sync_res.get("ok"):
            return {"ok": False, "error": sync_res.get("error")}
        processed = await runtime.process_inbox_changes(trigger_source="manual_sync")
        return {"ok": True, **sync_res, **processed}

    @app.get("/api/git/file")
    async def api_git_file(path: str = Query(..., min_length=1)):
        repo = runtime.store.get_settings().get("shared_git_repo", "")
        res = read_repo_file(repo, path)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error"))
        return res

    @app.get("/api/files/roots")
    async def api_files_roots():
        return {"roots": list_roots(runtime.file_roots)}

    @app.get("/api/files/list")
    async def api_files_list(path: str = Query(..., min_length=1), limit: int = Query(200, ge=1, le=500)):
        try:
            return await asyncio.to_thread(list_directory, path, roots=runtime.file_roots, limit=limit)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/files/view")
    async def api_files_view(path: str = Query(..., min_length=1)):
        try:
            return await asyncio.to_thread(read_file_preview, path, roots=runtime.file_roots)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.api_route("/api/files/raw", methods=["GET", "HEAD"])
    async def api_files_raw(path: str = Query(..., min_length=1), download: bool = Query(False)):
        def _inspect() -> tuple[Path, str]:
            resolved = resolve_safe_path(path, roots=runtime.file_roots, must_exist=True)
            if not resolved.is_file():
                raise ValueError("일반 파일이 아닙니다.")
            _kind, mime = classify_file(resolved)
            return resolved, mime

        try:
            resolved, mime = await asyncio.to_thread(_inspect)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        suffix_low = resolved.suffix.lower()
        mime_low = (mime or "").lower()
        attach_exts = {".apk", ".aab", ".dmg", ".pkg", ".ipa", ".html", ".htm", ".shtml", ".xhtml", ".xht", ".xml", ".xsl", ".xslt", ".mhtml", ".mht"}
        sandbox_exts = {".svg", ".svgz", ".html", ".htm", ".shtml", ".xhtml", ".xht", ".xml", ".xsl", ".xslt", ".mhtml", ".mht"}
        is_active_mime = any(tok in mime_low for tok in ("html", "xml", "svg"))
        as_attachment = bool(download) or suffix_low in attach_exts or ("html" in mime_low or ("xml" in mime_low and "svg" not in mime_low))
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": build_content_disposition(resolved.name, attachment=as_attachment),
        }
        if suffix_low in sandbox_exts or is_active_mime or (
            not as_attachment and suffix_low not in {".pdf", ".mp4", ".webm", ".mov", ".m4a", ".mp3", ".wav", ".ogg"}
        ):
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return FileResponse(str(resolved), media_type=mime, headers=headers)

    @app.post("/api/files/upload")
    async def api_files_upload(request: Request, filename: str = Query("")):
        fname = (filename or request.headers.get("x-filename") or "upload.bin").strip()
        uploads_dir = runtime.file_roots.get("uploads") or get_default_allowed_roots()["uploads"]
        gib = MIN_FREE_BYTES_AFTER_UPLOAD // (1024 ** 3)
        low_disk_msg = f"디스크 여유 공간이 {gib}GB 아래로 떨어질 수 있어 업로드를 중단했습니다."
        incoming = 0
        cl_raw = request.headers.get("content-length")
        if cl_raw is not None:
            try:
                incoming = int(cl_raw)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="올바르지 않은 Content-Length 헤더입니다.") from exc
            if incoming < 0:
                raise HTTPException(status_code=400, detail="올바르지 않은 Content-Length 헤더입니다.")
        if not await asyncio.to_thread(has_upload_headroom, uploads_dir, incoming):
            raise HTTPException(status_code=507, detail=low_disk_msg)

        path, fh = await asyncio.to_thread(open_upload_target, fname, uploads_dir=uploads_dir)
        written = 0
        last_check = 0
        try:
            async for chunk in request.stream():
                await asyncio.to_thread(fh.write, chunk)
                written += len(chunk)
                if written - last_check >= 64 * 1024 * 1024:
                    last_check = written
                    if not await asyncio.to_thread(has_upload_headroom, uploads_dir, 0):
                        raise HTTPException(status_code=507, detail=low_disk_msg)
        except BaseException:
            fh.close()
            path.unlink(missing_ok=True)
            raise
        fh.close()
        if written == 0:
            path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="빈 파일은 업로드할 수 없습니다.")
        saved = await asyncio.to_thread(describe_uploaded_file, path)
        return {"ok": True, "file": saved}

    _cockpit_refresh_lock = asyncio.Lock()

    @app.get("/api/cockpit/state")
    async def api_cockpit_state(refresh: bool = Query(False)):
        data = await asyncio.to_thread(load_cockpit_state)
        meta = data.get("meta") or {}
        if meta.get("source") == "local_agy":
            latest_ts = int(meta.get("latest_updated_at") or 0)
            stale = latest_ts <= 0 or (time.time() - latest_ts) >= AGY_QUOTA_CACHE_TTL_SEC
            if refresh or stale:
                async with _cockpit_refresh_lock:
                    data = await asyncio.to_thread(load_cockpit_state)
                    meta = data.get("meta") or {}
                    latest_ts = int(meta.get("latest_updated_at") or 0)
                    stale = latest_ts <= 0 or (time.time() - latest_ts) >= AGY_QUOTA_CACHE_TTL_SEC
                    if refresh or stale:
                        try:
                            panes = await asyncio.to_thread(list_herdr_agents)
                            idle_agy = next(
                                (
                                    p
                                    for p in panes
                                    if not p.get("machine")
                                    and p.get("agent") == "agy"
                                    and p.get("agent_status") in {"idle", "done"}
                                ),
                                None,
                            )
                            if idle_agy:
                                res = await run_herdr_slash_command(str(idle_agy["pane_id"]), "/usage")
                                if res.get("ok") and res.get("text"):
                                    fallback_email = str(idle_agy.get("account_email") or "")
                                    parsed = parse_agy_usage_text(
                                        str(res["text"]),
                                        fallback_email=fallback_email,
                                    )
                                    if parsed:
                                        await asyncio.to_thread(save_agy_quota_cache, parsed)
                                        data = await asyncio.to_thread(load_cockpit_state)
                        except Exception as exc:
                            log.warning("Local agy /usage refresh failed: %s", exc)
        if refresh:
            scan_scripts = [p for p in (FLOW_SCAN_SCRIPT, FLOW_MUSIC_SCAN_SCRIPT) if p.exists()]
            if scan_scripts:
                try:
                    venv_dirs = {
                        Path(sys.executable).parent,
                        Path(sys.executable).resolve().parent,
                    }
                    clean_path = os.pathsep.join(
                        d for d in os.environ.get("PATH", "").split(os.pathsep) if d and Path(d) not in venv_dirs
                    )
                    py_bin = (
                        os.environ.get("FLOW_SCAN_PYTHON", "").strip()
                        or shutil.which("python", path=clean_path)
                        or shutil.which("py", path=clean_path)
                        or sys.executable
                    )
                    updated_any = False
                    for script_path in scan_scripts:
                        proc = await asyncio.to_thread(
                            subprocess.run,
                            [py_bin, str(script_path)],
                            capture_output=True,
                            text=True,
                            timeout=20,
                        )
                        if proc.returncode == 0:
                            updated_any = True
                        else:
                            log.warning(
                                "Credit scan failed (%s, rc=%s): %s",
                                script_path.name,
                                proc.returncode,
                                (proc.stderr or "").strip(),
                            )
                    if updated_any:
                        data = await asyncio.to_thread(load_cockpit_state)
                except Exception as exc:
                    log.warning("Credit scan failed: %s", exc)
        return {**data, "flow_scanning": False}

    @app.get("/api/novel/status")
    async def api_novel_status():
        return await asyncio.to_thread(load_novel_status)

    @app.get("/api/flow-music/status")
    async def api_flow_music_status():
        return await asyncio.to_thread(load_flow_music_status)

    memory_db_path = (db_path.parent if db_path else (root / "data")) / "md_rag_index.db"
    memory_service = ReadOnlyMemoryService(db_path=memory_db_path)

    def _memory_error_response(exc: Exception) -> JSONResponse:
        if isinstance(exc, PermissionError):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        if isinstance(exc, FileNotFoundError):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        if isinstance(exc, ValueError):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        log.warning("Memory service error: %s", exc)
        return JSONResponse({"ok": False, "error": "Internal server error"}, status_code=500)

    @app.get("/memory")
    async def memory_redirect():
        return RedirectResponse(url="/memory/", status_code=307)

    @app.get("/memory/")
    @app.get("/memory/index.html")
    async def memory_index():
        idx = memory_service.resolve_asset("index.html")
        if idx is None:
            raise HTTPException(status_code=404, detail="Memory UI missing")
        html = idx.read_text(encoding="utf-8")
        # Embedded in the hub iframe: make the upstream "← Dashboard" link
        # navigate the top window instead of nesting the hub inside the iframe.
        html = html.replace('id="parent-home-link"', 'id="parent-home-link" target="_top"', 1)
        return HTMLResponse(
            html,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/memory/assets/{asset_name}")
    async def memory_asset(asset_name: str):
        asset_file = memory_service.resolve_asset(asset_name)
        if asset_file is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        media_types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }
        return FileResponse(
            str(asset_file),
            media_type=media_types.get(asset_file.suffix.lower(), "application/octet-stream"),
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/memory/api/overview")
    async def memory_api_overview():
        try:
            return await asyncio.to_thread(memory_service.get_overview)
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/graph")
    async def memory_api_graph(
        include_archive: bool = Query(True),
        semantic_bridges: bool = Query(True),
        bridge_min_sim: float = Query(0.78, ge=0.0, le=1.0),
    ):
        try:
            return await asyncio.to_thread(
                memory_service.get_graph,
                include_archive=include_archive,
                semantic_bridges=semantic_bridges,
                bridge_min_sim=bridge_min_sim,
            )
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/search")
    async def memory_api_search(
        q: str = Query(""),
        limit: int = Query(12, ge=1, le=100),
        chunks: bool = Query(True),
        semantic: str = Query(""),
        active_only: bool = Query(False),
        category: str = Query(""),
        category_only: bool = Query(False),
        folder: str = Query(""),
    ):
        sem_opt: bool | None = None
        low_sem = semantic.strip().lower()
        if low_sem in {"1", "true", "yes", "on"}:
            sem_opt = True
        elif low_sem in {"0", "false", "no", "off"}:
            sem_opt = False
        try:
            return await asyncio.to_thread(
                memory_service.run_search,
                q,
                limit=limit,
                chunks=chunks,
                semantic=sem_opt,
                active_only=active_only,
                category=category,
                category_only=category_only,
                folder=folder,
            )
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/note")
    async def memory_api_note(path: str = Query("")):
        try:
            return await asyncio.to_thread(memory_service.get_note, path)
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/worklogs")
    async def memory_api_worklogs():
        try:
            return await asyncio.to_thread(memory_service.list_worklogs)
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/audit")
    async def memory_api_audit():
        try:
            return await asyncio.to_thread(memory_service.get_audit)
        except Exception as exc:
            return _memory_error_response(exc)

    @app.get("/memory/api/mcp-config")
    async def memory_api_mcp_config():
        try:
            return await asyncio.to_thread(memory_service.get_mcp_configs)
        except Exception as exc:
            return _memory_error_response(exc)

    @app.post("/memory/api/sync")
    @app.post("/memory/api/worklogs/demote")
    @app.post("/memory/api/test-embed")
    async def memory_api_readonly_blocked():
        return JSONResponse(
            {"ok": False, "error": "Read-only search mode"},
            status_code=403,
        )

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        if not is_allowed_ip(ws.client.host if ws.client else None):
            await ws.close(code=1008)
            return
        await runtime.ws.connect(ws)
        try:
            while True:
                raw = await ws.receive_text()
                if raw == "ping" or '"ping"' in raw:
                    await ws.send_text(json.dumps({"type": "pong"}))
        except (WebSocketDisconnect, Exception):
            await runtime.ws.disconnect(ws)

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("HUB_PORT", "8795"))
    uvicorn.run("backend.server:app", host="0.0.0.0", port=port, reload=False)
