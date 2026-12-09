"""Direct Muse WebSocket/Noise-XX driver with per-profile Chrome cookie export."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("MUSE_NO_UPDATE_CHECK", "1")

try:
    from muse_cli import browsers
    from muse_cli import gateway as muse_gateway
    from muse_cli.cli import fmt_event, is_reply
    from muse_cli.gateway import AuthError, GatewayError, RETRYABLE_UPGRADE_STATUS

    MUSE_CLI_AVAILABLE = True
    _DEFAULT_SUPPORT = browsers.SUPPORT
    _ORIG_GATEWAY = muse_gateway.Gateway
    _ORIG_FETCH_SESSION_INFO = muse_gateway.fetch_session_info
    _ORIG_FETCH_ACCESS_TOKEN = muse_gateway.fetch_access_token
    _ORIG_LOAD_COOKIES = muse_gateway.load_cookies
except ImportError:  # pragma: no cover - optional dependency in portable builds
    MUSE_CLI_AVAILABLE = False
    browsers = None  # type: ignore[assignment]
    muse_gateway = None  # type: ignore[assignment]
    fmt_event = None  # type: ignore[assignment]
    is_reply = None  # type: ignore[assignment]

    class AuthError(RuntimeError):
        pass

    class GatewayError(RuntimeError):
        pass

    RETRYABLE_UPGRADE_STATUS = set()
    _DEFAULT_SUPPORT = None
    _ORIG_GATEWAY = None
    _ORIG_FETCH_SESSION_INFO = None
    _ORIG_FETCH_ACCESS_TOKEN = None
    _ORIG_LOAD_COOKIES = None

DEFAULT_COOKIES_DIR = Path(__file__).resolve().parent.parent / "data" / "muse_cookies"
TOKEN_CACHE_TTL_SEC = 12 * 60
POLL_INTERVAL_SEC = 1.0

# Exposed at module scope so tests can patch either backend.muse_ws_driver.* or muse_cli.gateway.*
Gateway = _ORIG_GATEWAY
fetch_session_info = _ORIG_FETCH_SESSION_INFO
fetch_access_token = _ORIG_FETCH_ACCESS_TOKEN
load_cookies = _ORIG_LOAD_COOKIES


def _gw_attr(name: str, orig: Any) -> Any:
    current = globals().get(name)
    if current is not orig:
        return current
    return getattr(muse_gateway, name)


def _chrome_local_state_path() -> Path:
    if browsers.SUPPORT != _DEFAULT_SUPPORT:
        return Path(browsers.SUPPORT) / "Google" / "Chrome" / "Local State"
    return Path(os.path.expanduser("~/Library/Application Support/Google/Chrome/Local State"))


def _validate_agent_id(agent_id: str) -> str:
    clean = str(agent_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise ValueError(f"유효하지 않은 agent_id입니다: {agent_id!r}")
    return clean


def _ensure_cookies_dir(cookies_dir: Path | None) -> Path:
    target = Path(cookies_dir) if cookies_dir is not None else DEFAULT_COOKIES_DIR
    target.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target, 0o700)
    except OSError:
        pass
    return target


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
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


def list_chrome_profiles() -> list[dict[str, str]]:
    """List local Chrome profiles that have cookie DBs, enriched with Local State names/emails."""
    if not MUSE_CLI_AVAILABLE or browsers is None:
        return []
    try:
        stores = browsers.cookie_stores(["chrome"])
    except Exception:
        return []
    if not stores:
        return []

    info_cache: dict[str, Any] = {}
    local_state_path = _chrome_local_state_path()
    try:
        if local_state_path.is_file():
            raw = json.loads(local_state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                prof = raw.get("profile")
                if isinstance(prof, dict) and isinstance(prof.get("info_cache"), dict):
                    info_cache = prof["info_cache"]
    except (OSError, ValueError, TypeError):
        info_cache = {}

    profiles: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, profile_id, _ in stores:
        pid = str(profile_id or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        meta = info_cache.get(pid)
        if not isinstance(meta, dict):
            meta = {}
        name = str(meta.get("name") or meta.get("gaia_name") or meta.get("shortcut_name") or pid).strip()
        email = str(meta.get("user_name") or meta.get("email") or "").strip()
        profiles.append(
            {
                "profile_id": pid,
                "name": name or pid,
                "email": email,
            }
        )
    return profiles


def export_chrome_profile_cookies(
    agent_id: str,
    profile_id: str,
    *,
    cookies_dir: Path | None = None,
) -> dict[str, Any]:
    """Extract muse.ai cookies from ONLY the specified Chrome profile and save atomically (0600)."""
    if not MUSE_CLI_AVAILABLE or browsers is None:
        return {"ok": False, "error": "muse-cli 패키지가 설치되어 있지 않습니다. (pip install muse-cli)"}
    try:
        clean_agent_id = _validate_agent_id(agent_id)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    clean_profile = str(profile_id or "").strip()
    if not clean_profile:
        return {"ok": False, "error": "Chrome profile_id가 설정되지 않았습니다."}

    try:
        stores = browsers.cookie_stores(["chrome"])
    except browsers.BrowserCookieError as exc:
        return {"ok": False, "error": str(exc)}
    except OSError as exc:
        return {"ok": False, "error": f"Chrome 프로필 목록을 읽을 수 없습니다: {exc}"}

    match = next(((name, prof, db_path) for name, prof, db_path in stores if prof == clean_profile), None)
    if match is None:
        return {"ok": False, "error": f"Chrome 프로필 '{clean_profile}'의 쿠키 DB를 찾을 수 없습니다."}

    _, _, db_path = match
    now = time.time()
    try:
        raw_rows = browsers._muse_rows(db_path)
        rows = [r for r in raw_rows if not r[4] or browsers._expires(r[4]) > now]
        if not any(r[1] == "hatch_sess" for r in rows):
            return {
                "ok": False,
                "error": f"Chrome '{clean_profile}'에 유효한 muse.ai 로그인(hatch_sess)이 없습니다.",
            }

        key = None
        if any(r[6] for r in rows):
            if not browsers.supported():
                return {"ok": False, "error": "Chrome 암호화 쿠키 복호화는 macOS에서만 지원됩니다."}
            _, service, account = browsers.BROWSERS["chrome"]
            key = browsers._safe_storage_key(service, account)

        cookies_map: dict[str, str] = {}
        for host, cname, _cpath, _secure, _expires_utc, value, blob in rows:
            if not cname:
                continue
            decoded = browsers._decrypt(blob, key, host) if blob else str(value or "")
            if cname not in cookies_map or decoded:
                cookies_map[cname] = decoded
    except browsers.BrowserCookieError as exc:
        return {"ok": False, "error": str(exc)}
    except OSError as exc:
        return {"ok": False, "error": f"쿠키 추출 중 오류: {exc}"}

    if not cookies_map.get("hatch_sess"):
        return {
            "ok": False,
            "error": f"Chrome '{clean_profile}'의 hatch_sess 쿠키 값이 비어 있습니다.",
        }

    try:
        target_dir = _ensure_cookies_dir(cookies_dir)
        dest = target_dir / f"{clean_agent_id}.json"
        _write_json_0600(
            dest,
            {
                "cookies": cookies_map,
                "profile_id": clean_profile,
                "updated_at": time.time(),
            },
        )
    except OSError as exc:
        return {"ok": False, "error": f"쿠키 파일 저장 실패: {exc}"}

    return {
        "ok": True,
        "agent_id": clean_agent_id,
        "profile_id": clean_profile,
        "cookie_count": len(cookies_map),
    }


class MuseWsDriver:
    """Async Muse WebSocket/Noise-XX driver compatible with EgoWebDriver."""

    def __init__(
        self,
        cookies_dir: Path | str | None = None,
        *,
        token_ttl_sec: float = TOKEN_CACHE_TTL_SEC,
    ) -> None:
        self.cookies_dir = Path(cookies_dir) if cookies_dir is not None else DEFAULT_COOKIES_DIR
        self._token_ttl_sec = float(token_ttl_sec)
        self._locks: dict[str, asyncio.Lock] = {}
        self._token_cache: dict[str, dict[str, Any]] = {}
        self._node_ids: dict[str, str] = {}

    def _lock_for(self, agent_id: str) -> asyncio.Lock:
        if agent_id not in self._locks:
            self._locks[agent_id] = asyncio.Lock()
        return self._locks[agent_id]

    def _load_cookies_for_agent(self, agent: dict[str, Any]) -> tuple[str, bool]:
        agent_id = _validate_agent_id(agent["id"])
        json_path = self.cookies_dir / f"{agent_id}.json"
        txt_path = self.cookies_dir / f"{agent_id}.txt"
        load_fn = _gw_attr("load_cookies", _ORIG_LOAD_COOKIES)

        for candidate in (json_path, txt_path):
            if not candidate.is_file():
                continue
            try:
                cookies = load_fn(str(candidate))
            except (AuthError, OSError):
                continue
            if cookies and cookies.strip():
                return cookies, False

        profile_id = str(agent.get("profile_id") or "").strip()
        if profile_id:
            exp = export_chrome_profile_cookies(agent_id, profile_id, cookies_dir=self.cookies_dir)
            if exp.get("ok") and json_path.is_file():
                cookies = load_fn(str(json_path))
                if cookies and cookies.strip():
                    return cookies, True
            raise AuthError(exp.get("error") or "Chrome 쿠키 자동 추출 실패")

        raise AuthError(f"{agent_id} 쿠키 파일이 없고 profile_id도 설정되지 않았습니다.")

    def _open_gateway(self, agent_id: str, cookies: str) -> tuple[Any, str]:
        fetch_session_info_fn = _gw_attr("fetch_session_info", _ORIG_FETCH_SESSION_INFO)
        fetch_access_token_fn = _gw_attr("fetch_access_token", _ORIG_FETCH_ACCESS_TOKEN)
        gateway_cls = _gw_attr("Gateway", _ORIG_GATEWAY)

        cookie_hash = hashlib.sha256(cookies.encode("utf-8")).hexdigest()
        now = time.monotonic()
        cached = self._token_cache.get(agent_id)
        if cached and cached.get("cookie_hash") == cookie_hash and now < float(cached.get("expires_at", 0)):
            vm_id = str(cached["vm_id"])
            access_token = str(cached["access_token"])
            try:
                gw = gateway_cls(cookies, vm_id=vm_id, access_token=access_token)
                return gw, str(getattr(gw, "vm_id", None) or vm_id)
            except AuthError:
                self._token_cache.pop(agent_id, None)
            except GatewayError as exc:
                if exc.status in RETRYABLE_UPGRADE_STATUS:
                    raise
                self._token_cache.pop(agent_id, None)

        info = fetch_session_info_fn(cookies)
        vm_id = str(info["vm_id"])
        access_token = str(fetch_access_token_fn(cookies))
        gw = gateway_cls(cookies, vm_id=vm_id, access_token=access_token)
        resolved_vm_id = str(getattr(gw, "vm_id", None) or vm_id)
        self._token_cache[agent_id] = {
            "cookie_hash": cookie_hash,
            "vm_id": resolved_vm_id,
            "access_token": access_token,
            "expires_at": time.monotonic() + self._token_ttl_sec,
        }
        return gw, resolved_vm_id

    @staticmethod
    def _close_gateway(gw: Any) -> None:
        close_fn = getattr(gw, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    async def _health_check_unlocked(self, agent: dict[str, Any], *, started_at: float) -> dict[str, Any]:
        agent_id = agent["id"]

        def _sync() -> dict[str, Any]:
            cookies, _ = self._load_cookies_for_agent(agent)
            gw, vm_id = self._open_gateway(agent_id, cookies)
            identity_name = ""
            try:
                try:
                    ident = gw.call_json("identity")
                    if isinstance(ident, dict):
                        identity_name = str(
                            ident.get("name")
                            or ident.get("display_name")
                            or ident.get("muse_id")
                            or ""
                        )
                except (GatewayError, TimeoutError):
                    identity_name = ""
            finally:
                self._close_gateway(gw)
            return {
                "ok": True,
                "status": "ok",
                "auth_required": False,
                "vm_id": vm_id,
                "identity_name": identity_name,
            }

        try:
            res = await asyncio.to_thread(_sync)
        except AuthError as exc:
            res = {
                "ok": False,
                "auth_required": True,
                "status": "auth_required",
                "error": str(exc),
            }
        except (GatewayError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
            res = {
                "ok": False,
                "auth_required": False,
                "status": "error",
                "error": str(exc),
            }
        res["duration_ms"] = int((time.monotonic() - started_at) * 1000)
        return res

    async def health_check(self, agent: dict[str, Any], *, close_after: bool = False) -> dict[str, Any]:
        if not MUSE_CLI_AVAILABLE:
            return {"ok": False, "status": "error", "error": "muse-cli 패키지가 설치되어 있지 않습니다. (pip install muse-cli)"}
        """Verify Muse cookies and Gateway connectivity without sending any chat message."""
        del close_after
        t0 = time.monotonic()
        async with self._lock_for(agent["id"]):
            return await self._health_check_unlocked(agent, started_at=t0)

    async def send_prompt(
        self,
        agent: dict[str, Any],
        prompt: str,
        *,
        wait_reply: bool = True,
        dry_run: bool = False,
        timeout: int = 120,
        reply_timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Send a prompt over Muse Gateway and optionally wait for the assistant reply."""
        if not MUSE_CLI_AVAILABLE:
            return {"ok": False, "error": "muse-cli 패키지가 설치되어 있지 않습니다. (pip install muse-cli)"}
        if dry_run:
            res = await self.health_check(agent, close_after=False)
            res["dry_run"] = True
            return res

        effective_timeout = reply_timeout_sec if reply_timeout_sec is not None else timeout
        t0 = time.monotonic()
        agent_id = agent["id"]
        profile_id = str(agent.get("profile_id") or "").strip()
        session_id = str(agent.get("session_id") or "").strip()
        scope = {"session_id": session_id} if session_id else {}
        node_id = self._node_ids.setdefault(agent_id, secrets.token_hex(8))

        def _send_once(cookies: str) -> dict[str, Any]:
            gw, vm_id = self._open_gateway(agent_id, cookies)
            try:
                h = gw.call_json("chat.history", body={"limit": 1, **scope})
                baseline = max((e.get("seq") or 0 for e in h.get("chat_events", [])), default=0)
                params = {
                    "items": [{"type": "text", "text": prompt}],
                    "node_id": node_id,
                    "capabilities": {},
                    **scope,
                }
                stream_sid = gw._open("chat.stream", body=params)
                if not wait_reply:
                    return {
                        "ok": True,
                        "sent": True,
                        "stream": stream_sid,
                        "reply": "",
                        "vm_id": vm_id,
                        "message_id": "",
                    }

                reply = None
                deadline = time.monotonic() + max(0, effective_timeout)
                while reply is None:
                    try:
                        h = gw.call_json("chat.history", body={"limit": 10, **scope})
                    except (GatewayError, TimeoutError):
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(min(POLL_INTERVAL_SEC, max(0.0, deadline - time.monotonic())))
                        continue
                    evs = sorted(h.get("chat_events", []), key=lambda e: e.get("seq", 0))
                    for ev in evs:
                        if is_reply(ev, baseline):
                            reply = fmt_event(ev)
                            break
                    if reply is not None or time.monotonic() >= deadline:
                        break
                    time.sleep(min(POLL_INTERVAL_SEC, max(0.0, deadline - time.monotonic())))

                if reply:
                    return {
                        "ok": True,
                        "sent": True,
                        "replied": True,
                        "reply": str(reply.get("text") or ""),
                        "vm_id": vm_id,
                        "message_id": str(reply.get("message_id") or ""),
                        "seq": int(reply.get("seq") or 0),
                    }
                return {
                    "ok": True,
                    "sent": True,
                    "replied": False,
                    "reply": "",
                    "vm_id": vm_id,
                    "message_id": "",
                    "note": f"no assistant reply within {effective_timeout}s",
                }
            finally:
                self._close_gateway(gw)

        def _sync_with_retry() -> dict[str, Any]:
            cookies, did_auto_export = self._load_cookies_for_agent(agent)
            try:
                return _send_once(cookies)
            except AuthError:
                self._token_cache.pop(agent_id, None)
                if did_auto_export or not profile_id:
                    raise
                exp = export_chrome_profile_cookies(agent_id, profile_id, cookies_dir=self.cookies_dir)
                if not exp.get("ok"):
                    raise AuthError(exp.get("error") or "Chrome 쿠키 갱신 실패")
                fresh_cookies, _ = self._load_cookies_for_agent(agent)
                return _send_once(fresh_cookies)

        async with self._lock_for(agent_id):
            try:
                res = await asyncio.to_thread(_sync_with_retry)
            except AuthError as exc:
                res = {
                    "ok": False,
                    "auth_required": True,
                    "status": "auth_required",
                    "error": str(exc),
                }
            except (GatewayError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
                res = {
                    "ok": False,
                    "auth_required": False,
                    "status": "error",
                    "error": str(exc),
                }
        res["duration_ms"] = int((time.monotonic() - t0) * 1000)
        return res

    async def sync_history(self, agent: dict[str, Any], *, limit: int = 20) -> dict[str, Any]:
        if not MUSE_CLI_AVAILABLE:
            return {"ok": False, "error": "muse-cli 패키지가 설치되어 있지 않습니다. (pip install muse-cli)", "messages": []}
        """Fetch recent chat history from Muse Gateway."""
        t0 = time.monotonic()
        agent_id = agent["id"]
        session_id = str(agent.get("session_id") or "").strip()
        body: dict[str, Any] = {"limit": int(limit)}
        if session_id:
            body["session_id"] = session_id

        def _sync() -> dict[str, Any]:
            cookies, _ = self._load_cookies_for_agent(agent)
            gw, vm_id = self._open_gateway(agent_id, cookies)
            try:
                d = gw.call_json("chat.history", body=body)
            finally:
                self._close_gateway(gw)
            events = sorted(d.get("chat_events", []), key=lambda e: e.get("seq") or 0)
            messages: list[dict[str, Any]] = []
            for ev in events:
                ev_name = str(ev.get("event_name") or "")
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                m = fmt_event(ev)
                text = str(m.get("text") or "").strip()
                if not text:
                    continue
                if ev_name:
                    if ev_name == "message.user":
                        role = "user"
                    elif ev_name == "message.assistant":
                        if not payload.get("status"):
                            continue
                        role = "assistant"
                    else:
                        # Exclude delta.presentation (e.g. browser-task:...) and system events
                        continue
                else:
                    raw_role = str(m.get("role") or "")
                    if raw_role in ("user", "message.user"):
                        role = "user"
                    elif raw_role in ("assistant", "message.assistant"):
                        role = "assistant"
                    else:
                        role = raw_role
                messages.append(
                    {
                        "seq": int(ev.get("seq") or 0),
                        "role": role,
                        "text": text,
                        "message_id": str(m.get("message_id") or ""),
                        "occurred_at_ms": int(ev.get("occurred_at_ms") or 0),
                    }
                )
            return {
                "ok": True,
                "vm_id": vm_id,
                "messages": messages,
                "latest_seq": max((int(e.get("seq") or 0) for e in events), default=0),
            }

        async with self._lock_for(agent_id):
            try:
                res = await asyncio.to_thread(_sync)
            except AuthError as exc:
                res = {
                    "ok": False,
                    "auth_required": True,
                    "status": "auth_required",
                    "error": str(exc),
                }
            except (GatewayError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
                res = {
                    "ok": False,
                    "auth_required": False,
                    "status": "error",
                    "error": str(exc),
                }
        res["duration_ms"] = int((time.monotonic() - t0) * 1000)
        return res

    async def fetch_recent_messages(self, agent: dict[str, Any], *, limit: int = 10) -> dict[str, Any]:
        """EgoWebDriver-compatible wrapper returning formatted string items alongside messages."""
        res = await self.sync_history(agent, limit=limit)
        if not res.get("ok"):
            return res
        items = [
            f"[웹 내가 보냄] {m['text']}" if m.get("role") == "user" else m["text"]
            for m in res.get("messages", [])
            if m.get("text")
        ]
        return {**res, "items": items}

    async def export_and_verify(self, agent: dict[str, Any], profile_id: str) -> dict[str, Any]:
        """Export cookies from the specified Chrome profile and immediately verify via health_check."""
        t0 = time.monotonic()
        agent_id = agent["id"]
        effective_profile = str(profile_id or agent.get("profile_id") or "").strip()
        if not effective_profile:
            return {
                "ok": False,
                "auth_required": True,
                "status": "auth_required",
                "error": "Chrome profile_id가 설정되지 않았습니다.",
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        async with self._lock_for(agent_id):
            exp = await asyncio.to_thread(
                export_chrome_profile_cookies,
                agent_id,
                effective_profile,
                cookies_dir=self.cookies_dir,
            )
            if not exp.get("ok"):
                return {
                    "ok": False,
                    "auth_required": True,
                    "status": "auth_required",
                    "profile_id": effective_profile,
                    "error": exp.get("error") or "Chrome 쿠키 추출 실패",
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                }
            self._token_cache.pop(agent_id, None)
            verify_agent = {**agent, "profile_id": effective_profile}
            res = await self._health_check_unlocked(verify_agent, started_at=t0)
            res["profile_id"] = effective_profile
            res["cookie_count"] = exp.get("cookie_count", 0)
            return res
