"""Direct Pickle SSE driver with Passkey (CTAP2 Hybrid) QR pairing and rotating token auth."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import platform
import re
import secrets
import subprocess
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

DEFAULT_BASE_URL = "https://character-api-prod.picklemem.com"
PASSKEY_REPO = "beyondworks/aigit"
PASSKEY_VER = "0.1.0"
PASSKEY_TAG = f"passkey-v{PASSKEY_VER}"

_PASSKEY_ASSETS: dict[tuple[str, str], str] = {
    ("darwin", "arm64"): "aigit-passkey-darwin-arm64",
    ("darwin", "x86_64"): "aigit-passkey-darwin-x64",
    ("darwin", "amd64"): "aigit-passkey-darwin-x64",
    ("linux", "x86_64"): "aigit-passkey-linux-x64",
    ("linux", "amd64"): "aigit-passkey-linux-x64",
    ("windows", "amd64"): "aigit-passkey-win32-x64.exe",
    ("windows", "x86_64"): "aigit-passkey-win32-x64.exe",
}

IOS_PROFILE: dict[str, str] = {
    "appVersion": "1.1.19",
    "appBuild": "202611071128",
    "platform": "ios",
    "userAgent": "Pickle/202611071128 CFNetwork/3860.700.1 Darwin/25.6.0",
    "language": "ko",
    "languageSource": "device_language",
    "acceptLanguage": "ko-KR,ko;q=0.9,en;q=0.8",
    "storefrontCountry": "KOR",
    "deviceRegion": "KR",
    "timezone": "Asia/Seoul",
    "vocabulary": "6d926b057792cf46",
}

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_STATUS_KO = {
    "connecting": "블루투스 터널 연결 중…",
    "connected": "폰과 연결됨 · 확인 중…",
    "handshaking": "패스키 핸드셰이크 중…",
    "waiting_touch": "폰에서 Face ID / 지문 인증을 완료해 주세요",
    "signing": "폰에서 패스키 서명 대기 중…",
    "processing": "인증 처리 중…",
    "verifying": "피클 서버 로그인 확인 중…",
}

_ERROR_KO = {
    "bluetooth_denied": "맥의 블루투스 권한이 거부되었습니다. 시스템 설정 → 개인정보 보호 및 보안 → Bluetooth에서 허용해 주세요.",
    "bluetooth_unavailable": "맥의 블루투스가 꺼져 있거나 사용할 수 없습니다. 블루투스를 켜고 다시 시도해 주세요.",
    "cancelled": "폰에서 패스키 인증이 취소되었습니다.",
    "timeout": "인증 시간이 초과되었습니다. 새 QR을 발급받아 다시 스캔해 주세요.",
    "phone_verification_required": "피클 모바일 앱에서 먼저 휴대폰 번호 인증을 완료해 주세요.",
}


def strip_pickle_bubbles(text: str) -> str:
    """Extract clean text from Pickle `<bubble>...</bubble>` XML wrappers."""
    raw = str(text or "")
    parts = [m.group(1).strip() for m in re.finditer(r"<bubble>([\s\S]*?)</bubble>", raw)]
    parts = [p for p in parts if p]
    if parts:
        return "\n\n".join(parts)
    return re.sub(r"</?bubble>", "", raw).strip()


def rewrite_pickle_inline_images(agent_id: str, text: str, inline_images: dict[str, Any] | None) -> str:
    """Rewrite Pickle internal `workdir/...` markdown image paths to ACC proxy URLs."""
    out = str(text or "")
    if not isinstance(inline_images, dict) or not inline_images or not agent_id:
        return out
    q_aid = urllib.parse.quote(str(agent_id), safe="")
    appended: list[str] = []
    for raw_key, raw_attach in inline_images.items():
        key = str(raw_key or "").strip()
        attach = str(raw_attach or "").strip().lstrip("/")
        if not attach or ".." in attach.split("/") or "\\" in attach:
            continue
        proxy_url = f"/api/pickle/{q_aid}/attachment?path={urllib.parse.quote(attach, safe='/')}"
        if key and key in out:
            out = out.replace(f"]({key})", f"]({proxy_url})")
        elif proxy_url not in out:
            appended.append(f"![이미지]({proxy_url})")
    if appended:
        out = (out.rstrip() + "\n\n" + "\n".join(appended)).strip()
    return out


def _validate_agent_id(agent_id: str) -> str:
    clean = str(agent_id or "").strip().lower()
    if not _AGENT_ID_RE.match(clean):
        raise ValueError(f"유효하지 않은 agent_id입니다: {agent_id!r}")
    return clean


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _decode_jwt_exp(jwt_token: str) -> float:
    parts = str(jwt_token or "").split(".")
    if len(parts) < 2:
        return 0.0
    seg = parts[1]
    pad = "=" * (-len(seg) % 4)
    try:
        raw = base64.urlsafe_b64decode(seg + pad)
        data = json.loads(raw.decode("utf-8"))
        return float(data.get("exp") or 0.0)
    except Exception:
        return 0.0


def render_qr_svg(url: str) -> str:
    """Render compact inline SVG QR code for a caBLE FIDO2 URL."""
    txt = str(url or "").strip()
    if not txt:
        return ""
    try:
        import segno
        qr = segno.make(txt, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", omitsize=True, border=4, xmldecl=False, svgclass="pickle-qr-svg")
        return buf.getvalue().decode("utf-8")
    except Exception:
        return ""


def parse_sha256_sums(text: str, filename: str) -> str | None:
    for raw in str(text or "").splitlines():
        m = re.match(r"^([0-9a-f]{64})\s+\*?(.+)$", raw.strip(), re.IGNORECASE)
        if m and Path(m.group(2).strip()).name == filename:
            return m.group(1).lower()
    return None


class SseParser:
    """Incremental Server-Sent Events parser matching openpickle `events.ts`."""

    def __init__(self) -> None:
        self._buf = ""
        self._event = ""
        self._data: list[str] = []
        self._id: str | None = None
        self._retry: int | None = None

    def push(self, chunk: str) -> list[dict[str, Any]]:
        if not chunk:
            return []
        self._buf += chunk.replace("\r\n", "\n").replace("\r", "\n")
        frames: list[dict[str, Any]] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            frame = self._handle_line(line)
            if frame is not None:
                frames.append(frame)
        return frames

    def _handle_line(self, line: str) -> dict[str, Any] | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        elif field == "id":
            self._id = value
        elif field == "retry" and value.isdigit():
            self._retry = int(value)
        return None

    def _dispatch(self) -> dict[str, Any] | None:
        empty = not self._data and self._retry is None
        frame: dict[str, Any] = {
            "event": self._event or "message",
            "data": "\n".join(self._data),
        }
        if self._id is not None:
            frame["id"] = self._id
        if self._retry is not None:
            frame["retry"] = self._retry
        self._event = ""
        self._data = []
        self._retry = None
        return None if empty else frame


class PickleDriver:
    """Native Python Pickle SSE client & Passkey QR login manager."""

    def __init__(
        self,
        sessions_dir: str | Path,
        bin_dir: str | Path,
        *,
        base_url: str = DEFAULT_BASE_URL,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.bin_dir = Path(bin_dir)
        self.base_url = base_url.rstrip("/")
        self.launch_id = str(uuid.uuid4())
        self._auth_locks: dict[str, asyncio.Lock] = {}
        self._jwt_cache: dict[str, tuple[str, float]] = {}
        self._passkey_jobs: dict[str, dict[str, Any]] = {}
        self._passkey_procs: dict[str, asyncio.subprocess.Process] = {}

    def _session_path(self, agent_id: str) -> Path:
        return self.sessions_dir / f"{_validate_agent_id(agent_id)}.json"

    def _auth_lock(self, agent_id: str) -> asyncio.Lock:
        lock = self._auth_locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._auth_locks[agent_id] = lock
        return lock

    def _read_session_raw(self, agent_id: str) -> dict[str, Any]:
        p = self._session_path(agent_id)
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def has_session(self, agent_id: str) -> bool:
        try:
            data = self._read_session_raw(agent_id)
            return bool(str(data.get("login_session_token") or "").strip())
        except ValueError:
            return False

    def session_info(self, agent_id: str) -> dict[str, Any]:
        """Return safe non-secret session metadata (NEVER includes login_session_token)."""
        try:
            data = self._read_session_raw(agent_id)
        except ValueError:
            return {"connected": False, "room_id": "", "character_name": "", "user_id": "", "last_seq": 0, "updated_at": 0.0}
        connected = bool(str(data.get("login_session_token") or "").strip())
        return {
            "connected": connected,
            "room_id": str(data.get("room_id") or ""),
            "character_name": str(data.get("character_name") or ""),
            "user_id": str(data.get("user_id") or ""),
            "last_seq": int(data.get("last_seq") or 0),
            "updated_at": float(data.get("updated_at") or 0.0),
        }

    def logout(self, agent_id: str) -> dict[str, Any]:
        clean = _validate_agent_id(agent_id)
        self._jwt_cache.pop(clean, None)
        p = self._session_path(clean)
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": True, "agent_id": clean}

    @staticmethod
    def _identity_headers(launch_id: str) -> dict[str, str]:
        return {
            "Accept": "*/*",
            "Accept-Language": IOS_PROFILE["acceptLanguage"],
            "User-Agent": IOS_PROFILE["userAgent"],
            "Pragma": "no-cache",
            "Cache-Control": "no-cache",
            "X-Client-Version": IOS_PROFILE["appVersion"],
            "X-Client-Build": IOS_PROFILE["appBuild"],
            "X-Client-Launch-Id": launch_id,
            "X-Pickle-Language": IOS_PROFILE["language"],
            "X-Pickle-Language-Source": IOS_PROFILE["languageSource"],
            "X-Pickle-Device-Region": IOS_PROFILE["deviceRegion"],
            "X-Pickle-Store-Country-Resolved": "true",
            "X-Pickle-Storefront-Country": IOS_PROFILE["storefrontCountry"],
        }

    @staticmethod
    def _signin_headers() -> dict[str, str]:
        return {
            "X-Pickle-Onboarding-Flow": "4",
            "X-Pickle-Sign-In-Flow": "2",
            "X-Client-Timezone": IOS_PROFILE["timezone"],
            "X-Client-Platform": IOS_PROFILE["platform"],
        }

    async def _get_access_token(self, agent_id: str, *, force_refresh: bool = False) -> str:
        clean = _validate_agent_id(agent_id)
        async with self._auth_lock(clean):
            cached = self._jwt_cache.get(clean)
            if not force_refresh and cached and (cached[1] - 60.0) > time.time():
                return cached[0]

            raw = self._read_session_raw(clean)
            login_token = str(raw.get("login_session_token") or "").strip()
            if not login_token:
                raise PermissionError("피클 패스키 로그인이 필요합니다.")

            headers = {
                **self._identity_headers(self.launch_id),
                **self._signin_headers(),
                "X-Pickle-Login-Session-Rotation": "1",
                "Content-Type": "application/json",
            }
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{self.base_url}/api/login-sessions/refresh",
                    headers=headers,
                    json={"login_session_token": login_token},
                )
            if resp.status_code in (401, 403):
                raise PermissionError("피클 로그인 세션이 만료되었습니다. 패스키 QR을 다시 스캔해 주세요.")
            if not resp.is_success:
                raise RuntimeError(f"피클 토큰 갱신 실패 (HTTP {resp.status_code})")

            data = resp.json()
            new_login_token = str(data.get("login_session_token") or "").strip()
            jwt_token = str(data.get("login_session_jwt") or "").strip()
            if not new_login_token or not jwt_token:
                raise RuntimeError("피클 토큰 갱신 응답이 올바르지 않습니다.")

            # Persist rotated login_session_token immediately before caching JWT
            updated = dict(raw)
            updated["login_session_token"] = new_login_token
            updated["updated_at"] = time.time()
            _write_json_0600(self._session_path(clean), updated)

            exp = _decode_jwt_exp(jwt_token)
            self._jwt_cache[clean] = (jwt_token, exp if exp > 0 else time.time() + 300.0)
            return jwt_token

    async def _api_request(
        self,
        agent_id: str,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        token = await self._get_access_token(agent_id)
        headers = {
            **self._identity_headers(self.launch_id),
            "Authorization": f"Bearer {token}",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                json=json_body,
                params=params,
            )
            if resp.status_code == 401:
                token = await self._get_access_token(agent_id, force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = await client.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=headers,
                    json=json_body,
                    params=params,
                )

        if resp.status_code in (401, 403):
            raise PermissionError("피클 인증이 만료되었습니다. 패스키 QR을 다시 스캔해 주세요.")
        if not resp.is_success:
            detail = resp.text[:240]
            raise RuntimeError(f"Pickle API {method} {path} HTTP {resp.status_code}: {detail}")
        if not resp.text.strip():
            return {}
        return resp.json()

    async def sync(self, agent_id: str) -> dict[str, Any]:
        clean = _validate_agent_id(agent_id)
        data = await self._api_request(clean, "GET", "/api/sync")
        rooms = data.get("rooms") if isinstance(data.get("rooms"), list) else []
        char_room = next((r for r in rooms if isinstance(r, dict) and r.get("kind") == "character"), None)
        if char_room is None and rooms:
            char_room = rooms[0] if isinstance(rooms[0], dict) else None
        room_id = str((char_room or {}).get("room_id") or (char_room or {}).get("id") or "")
        character = data.get("character") if isinstance(data.get("character"), dict) else {}
        char_name = str(character.get("name") or (char_room or {}).get("title") or "").strip()
        if not char_name:
            try:
                ch_info = await self._api_request(clean, "GET", "/api/character")
                char_name = str(ch_info.get("name") or ch_info.get("display_name") or "").strip()
            except Exception:
                pass

        raw = self._read_session_raw(clean)
        if raw.get("login_session_token"):
            raw["room_id"] = room_id
            if char_name:
                raw["character_name"] = char_name
            raw["updated_at"] = time.time()
            _write_json_0600(self._session_path(clean), raw)

        return {"ok": True, "room_id": room_id, "character_name": char_name}

    async def health_check(self, agent_id: str | dict[str, Any]) -> dict[str, Any]:
        raw_id = str(agent_id.get("id") or "") if isinstance(agent_id, dict) else agent_id
        clean = _validate_agent_id(raw_id)
        if not self.has_session(clean):
            return {
                "ok": False,
                "status": "auth_required",
                "auth_required": True,
                "error": "피클 패스키 QR 로그인이 필요합니다.",
            }
        try:
            synced = await self.sync(clean)
            return {"ok": True, "status": "ok", **synced}
        except PermissionError as exc:
            return {"ok": False, "status": "auth_required", "auth_required": True, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)}

    async def _ensure_room_id(self, agent_id: str) -> str:
        info = self.session_info(agent_id)
        if info["room_id"]:
            return info["room_id"]
        synced = await self.sync(agent_id)
        room_id = str(synced.get("room_id") or "")
        if not room_id:
            raise RuntimeError("피클 캐릭터 방(room_id)을 찾지 못했습니다.")
        return room_id

    @staticmethod
    def _normalize_history_messages(raw_items: Any, *, agent_id: str = "") -> list[dict[str, Any]]:
        if not isinstance(raw_items, list):
            return []
        out: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            text = strip_pickle_bubbles(str(item.get("text") or ""))
            text = rewrite_pickle_inline_images(agent_id, text, item.get("inline_images"))
            if not text:
                continue
            out.append(
                {
                    "id": str(item.get("id") or ""),
                    "seq": int(item.get("seq") or 0),
                    "role": role,
                    "text": text,
                    "created_at": float(item.get("at") or 0.0),
                }
            )
        out.sort(key=lambda m: (m["seq"], m["created_at"]))
        return out

    async def sync_history(self, agent: dict[str, Any], *, limit: int = 30) -> dict[str, Any]:
        aid = _validate_agent_id(agent.get("id", ""))
        if not self.has_session(aid):
            return {"ok": False, "auth_required": True, "error": "피클 패스키 로그인이 필요합니다."}
        try:
            room_id = await self._ensure_room_id(aid)
            info = self.session_info(aid)
            after_seq = int(info.get("last_seq") or 0)
            if after_seq > 0:
                res = await self._api_request(
                    aid,
                    "GET",
                    f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/history/delta",
                    params={"after_seq": after_seq, "limit": max(1, min(limit, 200))},
                )
                msgs = self._normalize_history_messages(res.get("items") or res.get("messages"), agent_id=aid)
            else:
                res = await self._api_request(
                    aid,
                    "GET",
                    f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/history",
                )
                msgs = self._normalize_history_messages(res.get("items") or res.get("messages"), agent_id=aid)[-limit:]
            if msgs:
                max_seq = max(int(m.get("seq") or 0) for m in msgs)
                if max_seq > after_seq:
                    raw = self._read_session_raw(aid)
                    if raw.get("login_session_token"):
                        raw["last_seq"] = max_seq
                        raw["updated_at"] = time.time()
                        _write_json_0600(self._session_path(aid), raw)
            return {"ok": True, "room_id": room_id, "messages": msgs}
        except PermissionError as exc:
            return {"ok": False, "auth_required": True, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def send_prompt(
        self,
        agent: dict[str, Any],
        content: str,
        *,
        wait_reply: bool = True,
        dry_run: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        aid = _validate_agent_id(agent.get("id", ""))
        if not self.has_session(aid):
            return {"ok": False, "auth_required": True, "error": "피클 패스키 QR 로그인이 필요합니다."}
        try:
            room_id = await self._ensure_room_id(aid)
        except PermissionError as exc:
            return {"ok": False, "auth_required": True, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        if dry_run:
            return {"ok": True, "dry_run": True, "room_id": room_id}

        baseline_seq = int(self.session_info(aid).get("last_seq") or 0)
        client_msg_id = str(uuid.uuid4())
        send_payload = {
            "text": str(content or "").strip(),
            "client_msg_id": client_msg_id,
            "in_call": False,
        }

        if not wait_reply:
            try:
                res = await self._api_request(
                    aid,
                    "POST",
                    f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/messages",
                    json_body=send_payload,
                )
                return {
                    "ok": True,
                    "room_id": room_id,
                    "seq": int(res.get("seq") or 0),
                    "message_id": str(res.get("id") or client_msg_id),
                }
            except PermissionError as exc:
                return {"ok": False, "auth_required": True, "error": str(exc)}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        reply_parts: list[str] = []
        seen_ids: set[str] = set()
        max_seq = baseline_seq
        last_msg_id = ""
        sent_ok = False

        try:
            token = await self._get_access_token(aid)
            headers = {
                **self._identity_headers(self.launch_id),
                "Authorization": f"Bearer {token}",
                "Accept": "text/event-stream",
            }
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=15.0)) as client:
                async with client.stream("GET", f"{self.base_url}/api/events", headers=headers) as sse_resp:
                    if not sse_resp.is_success:
                        raise RuntimeError(f"Pickle SSE 연결 실패 (HTTP {sse_resp.status_code})")

                    send_res = await self._api_request(
                        aid,
                        "POST",
                        f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/messages",
                        json_body=send_payload,
                    )
                    sent_ok = True
                    sent_seq = int(send_res.get("seq") or baseline_seq)
                    if sent_seq > max_seq:
                        max_seq = sent_seq

                    parser = SseParser()
                    deadline = time.monotonic() + timeout_sec
                    turn_finished = False
                    async for chunk in sse_resp.aiter_text():
                        if time.monotonic() > deadline:
                            break
                        for frame in parser.push(chunk):
                            ev_name = frame.get("event") or "message"
                            raw_data = frame.get("data") or ""
                            if not raw_data:
                                continue
                            try:
                                ev_data = json.loads(raw_data)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(ev_data, dict):
                                continue

                            ev_kind = str(ev_data.get("kind") or ev_name or "")
                            if ev_kind == "user" and str(ev_data.get("id") or "") == client_msg_id:
                                u_seq = int(ev_data.get("seq") or 0)
                                if u_seq > sent_seq:
                                    sent_seq = u_seq
                                if u_seq > max_seq:
                                    max_seq = u_seq
                                continue

                            if ev_kind == "assistant":
                                ev_room = str(ev_data.get("room_id") or "")
                                if ev_room and ev_room != room_id:
                                    continue
                                seq = int(ev_data.get("seq") or 0)
                                if seq and sent_seq and seq <= sent_seq:
                                    continue
                                mid = str(ev_data.get("id") or "")
                                txt = strip_pickle_bubbles(str(ev_data.get("text") or ""))
                                txt = rewrite_pickle_inline_images(aid, txt, ev_data.get("inline_images"))
                                dedupe_key = mid or f"seq:{seq}"
                                if txt and dedupe_key not in seen_ids:
                                    seen_ids.add(dedupe_key)
                                    reply_parts.append(txt)
                                if seq > max_seq:
                                    max_seq = seq
                                if mid:
                                    last_msg_id = mid
                            elif ev_kind == "responder":
                                if ev_data.get("state") == "chat_turn_finished" and reply_parts:
                                    turn_finished = True
                                    break
                            elif ev_kind == "pending":
                                if ev_data.get("on") is False and reply_parts:
                                    turn_finished = True
                                    break
                        if turn_finished:
                            break
        except PermissionError as exc:
            return {"ok": False, "auth_required": True, "error": str(exc)}
        except Exception as exc:
            if not sent_ok:
                return {"ok": False, "error": str(exc)}

        if not reply_parts and sent_ok:
            try:
                delta = await self._api_request(
                    aid,
                    "GET",
                    f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/history/delta",
                    params={"after_seq": max_seq, "limit": 20},
                )
                for msg in self._normalize_history_messages(delta.get("items") or delta.get("messages"), agent_id=aid):
                    if msg["role"] == "assistant" and msg["text"]:
                        reply_parts.append(msg["text"])
                        if msg["seq"] > max_seq:
                            max_seq = msg["seq"]
                        if msg["id"]:
                            last_msg_id = msg["id"]
            except Exception:
                pass

        if max_seq > baseline_seq:
            raw = self._read_session_raw(aid)
            if raw.get("login_session_token"):
                raw["last_seq"] = max_seq
                raw["updated_at"] = time.time()
                _write_json_0600(self._session_path(aid), raw)

        reply_text = "\n\n".join(reply_parts).strip()
        if not reply_text:
            return {"ok": False, "error": "피클 응답을 시간 내에 받지 못했습니다.", "room_id": room_id}

        return {
            "ok": True,
            "reply": reply_text,
            "seq": max_seq,
            "message_id": last_msg_id,
            "room_id": room_id,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    async def fetch_attachment(self, agent_id: str, rel_path: str, *, thumbnail: bool = False) -> tuple[bytes, str]:
        """Download a Pickle attachment (or its thumbnail) using the agent's JWT."""
        clean = str(rel_path or "").strip().lstrip("/")
        if not clean or "\\" in clean or ".." in clean.split("/"):
            raise ValueError("유효하지 않은 첨부 경로입니다.")
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in clean.split("/") if seg)
        if not encoded:
            raise ValueError("유효하지 않은 첨부 경로입니다.")

        async def _get(path: str, *, force_refresh: bool = False) -> httpx.Response:
            jwt = await self._get_access_token(agent_id, force_refresh=force_refresh)
            async with httpx.AsyncClient(timeout=20.0) as client:
                return await client.get(
                    f"{self.base_url}{path}",
                    headers={"Authorization": f"Bearer {jwt}"},
                )

        target_path = f"/api/attachments/{encoded}/thumbnail" if thumbnail else f"/api/attachments/{encoded}"
        resp = await _get(target_path)
        if resp.status_code == 401:
            resp = await _get(target_path, force_refresh=True)
        if thumbnail and resp.status_code == 404:
            resp = await _get(f"/api/attachments/{encoded}")
        if resp.status_code >= 400:
            raise RuntimeError(f"Pickle attachment HTTP {resp.status_code}")
        ctype = str(resp.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
        return resp.content, ctype

    # --- Passkey (CTAP2 Hybrid / caBLE v2) QR Helper ---

    @staticmethod
    def _helper_asset_name() -> str:
        sys_name = platform.system().lower()
        mach = platform.machine().lower()
        asset = _PASSKEY_ASSETS.get((sys_name, mach))
        if not asset:
            raise RuntimeError(f"지원하지 않는 플랫폼입니다: {sys_name}/{mach}")
        return asset

    def _helper_bin_path(self) -> Path:
        suffix = ".exe" if platform.system().lower() == "windows" else ""
        return self.bin_dir / f"aigit-passkey{suffix}"

    @staticmethod
    def _matches_helper_version(bin_path: Path) -> bool:
        if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
            return False
        try:
            res = subprocess.run(
                [str(bin_path), "--version"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return res.returncode == 0 and res.stdout.strip() == f"aigit-passkey {PASSKEY_VER}"
        except Exception:
            return False

    def ensure_passkey_helper_sync(self) -> Path:
        dest = self._helper_bin_path()
        if self._matches_helper_version(dest):
            return dest

        asset = self._helper_asset_name()
        base = f"https://github.com/{PASSKEY_REPO}/releases/download/{PASSKEY_TAG}"
        with urllib.request.urlopen(f"{base}/SHA256SUMS.txt", timeout=20) as r:
            sums_txt = r.read().decode("utf-8", "replace")
        expected = parse_sha256_sums(sums_txt, asset)
        if not expected:
            raise RuntimeError(f"SHA256SUMS.txt에서 {asset} 체크섬을 찾지 못했습니다.")

        with urllib.request.urlopen(f"{base}/{asset}", timeout=120) as r:
            binary = r.read()
        actual = hashlib.sha256(binary).hexdigest().lower()
        if actual != expected:
            raise RuntimeError("aigit-passkey 바이너리 SHA-256 무결성 검증에 실패했습니다.")

        self.bin_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
        try:
            tmp.write_bytes(binary)
            os.chmod(tmp, 0o755)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return dest

    def get_passkey_status(self, agent_id: str) -> dict[str, Any]:
        clean = _validate_agent_id(agent_id)
        job = self._passkey_jobs.get(clean)
        if not job:
            return {"state": "idle", "step_label": "", "qr_url": "", "qr_svg": "", "error": ""}
        return dict(job)

    async def cancel_passkey_login(self, agent_id: str) -> dict[str, Any]:
        clean = _validate_agent_id(agent_id)
        proc = self._passkey_procs.pop(clean, None)
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
        job = self._passkey_jobs.get(clean)
        if job and job.get("state") not in {"done", "error"}:
            job["state"] = "cancelled"
            job["step_label"] = "취소됨"
            job["updated_at"] = time.time()
        return {"ok": True, "agent_id": clean}

    async def start_passkey_login(
        self,
        agent_id: str,
        *,
        on_update: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        on_complete: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        clean = _validate_agent_id(agent_id)
        await self.cancel_passkey_login(clean)

        helper = await asyncio.to_thread(self.ensure_passkey_helper_sync)
        session_path = self._session_path(clean)
        session_path.parent.mkdir(parents=True, exist_ok=True)

        job: dict[str, Any] = {
            "state": "starting",
            "step_label": "패스키 QR 준비 중…",
            "qr_url": "",
            "qr_svg": "",
            "error": "",
            "user_id": "",
            "character_name": "",
            "room_id": "",
            "started_at": time.time(),
            "updated_at": time.time(),
        }
        self._passkey_jobs[clean] = job

        proc = await asyncio.create_subprocess_exec(
            str(helper),
            "--out",
            str(session_path),
            "--timeout-secs",
            "180",
            "--watch-stdin",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._passkey_procs[clean] = proc
        first_event = asyncio.Event()

        async def _reader() -> None:
            try:
                assert proc.stdout is not None
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    kind = ev.get("event")
                    if kind == "qr":
                        url = str(ev.get("url") or "").strip()
                        job["state"] = "qr_ready"
                        job["qr_url"] = url
                        job["qr_svg"] = render_qr_svg(url)
                        job["step_label"] = "폰 카메라로 QR을 스캔해 주세요"
                        job["updated_at"] = time.time()
                        first_event.set()
                    elif kind == "status":
                        st = str(ev.get("state") or "")
                        job["step_label"] = _STATUS_KO.get(st, f"진행 중 ({st})…")
                        if job["state"] == "starting":
                            job["state"] = "connecting"
                        job["updated_at"] = time.time()
                    elif kind == "done":
                        job["user_id"] = str(ev.get("user_id") or "")
                        try:
                            synced = await self.sync(clean)
                            job["character_name"] = str(synced.get("character_name") or "")
                            job["room_id"] = str(synced.get("room_id") or "")
                        except Exception:
                            pass
                        job["state"] = "done"
                        job["step_label"] = "피클 연결 완료!"
                        job["updated_at"] = time.time()
                        first_event.set()
                        if on_complete is not None:
                            await on_complete(clean, self.session_info(clean))
                    elif kind == "error":
                        code = str(ev.get("code") or "unknown")
                        msg = str(ev.get("message") or "패스키 로그인 실패")
                        job["state"] = "error"
                        job["error"] = _ERROR_KO.get(code, msg)
                        job["step_label"] = "연결 실패"
                        job["updated_at"] = time.time()
                        first_event.set()

                    if on_update is not None:
                        await on_update(clean, dict(job))

                rc = await proc.wait()
                if rc != 0 and job["state"] not in {"done", "error", "cancelled"}:
                    err_txt = ""
                    if proc.stderr is not None:
                        err_txt = (await proc.stderr.read()).decode("utf-8", "replace").strip()
                    job["state"] = "error"
                    job["error"] = err_txt or f"패스키 헬퍼가 종료되었습니다 (exit {rc})"
                    job["step_label"] = "연결 실패"
                    job["updated_at"] = time.time()
                    first_event.set()
                    if on_update is not None:
                        await on_update(clean, dict(job))
            finally:
                if self._passkey_procs.get(clean) is proc:
                    self._passkey_procs.pop(clean, None)

        asyncio.create_task(_reader())
        try:
            await asyncio.wait_for(first_event.wait(), timeout=6.0)
        except asyncio.TimeoutError:
            pass
        return dict(job)

    async def close(self) -> None:
        for aid in list(self._passkey_procs.keys()):
            await self.cancel_passkey_login(aid)
