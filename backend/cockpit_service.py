"""Read-only loader for local Cockpit Tools 1.5.3 snapshots and Flow credits.

Decrypts AES-256-GCM account envelopes strictly in memory and extracts only
non-secret quota/tier summary DTOs (never emitting OAuth tokens or secrets).
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None  # type: ignore[assignment]

COCKPIT_DATA_DIR = Path.home() / ".antigravity_cockpit"
AGY_CLI_DIR = Path.home() / ".gemini" / "antigravity-cli"
AGY_QUOTA_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "agy_quota_cache.json"
AGY_QUOTA_CACHE_TTL_SEC = 180
FLOW_SNAPSHOT_PATH = Path.home() / ".aside" / "flow_credit_snapshot.json"
FLOW_SCAN_SCRIPT = COCKPIT_DATA_DIR / "flow_credit_fast_scan.py"
FLOW_MUSIC_SNAPSHOT_PATH = Path.home() / ".aside" / "flow_music_credit_snapshot.json"
FLOW_MUSIC_SCAN_SCRIPT = COCKPIT_DATA_DIR / "flow_music_credit_scan.py"
SWARM_STATE_PATH = Path.home() / ".local" / "state" / "swarm-engine" / "tasks.json"
KEY_FILENAME = "secure-account-storage.key"

_AGY_EMAIL_RE = re.compile(r"Account:\s*([^\s@]+@[^\s]+)", re.IGNORECASE)
_AGY_LOG_EMAIL_RE = re.compile(r"applyAuthResult:\s*email=([^\s,]+)")
_AGY_REFRESH_RE = re.compile(r"Refreshes\s+in\s+(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m)?", re.IGNORECASE)
_AGY_PCT_RE = re.compile(r"\]\s*(\d+(?:\.\d+)?)\s*%?|(\d+(?:\.\d+)?)\s*%")


def _load_aes_key(data_dir: Path) -> bytes | None:
    key_file = data_dir / KEY_FILENAME
    if not key_file.exists():
        return None
    try:
        raw = key_file.read_text(encoding="utf-8").strip()
        key_bytes = base64.b64decode(raw)
        return key_bytes if len(key_bytes) == 32 else None
    except Exception:
        return None


def _read_account_json(path: Path, key_bytes: bytes | None) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None

    if obj.get("algorithm") == "AES-256-GCM" and obj.get("version") == 1:
        if key_bytes is None or AESGCM is None:
            return None
        try:
            nonce = base64.b64decode(str(obj.get("nonce") or "").strip())
            ciphertext = base64.b64decode(str(obj.get("ciphertext") or "").strip())
            plaintext = AESGCM(key_bytes).decrypt(nonce, ciphertext, None)
            decrypted = json.loads(plaintext.decode("utf-8"))
            return decrypted if isinstance(decrypted, dict) else None
        except Exception:
            return None

    return obj


def _normalize_tier(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    if "ultra" in val:
        return "ULTRA"
    if "pro" in val:
        return "PRO"
    if val == "free" or "free" in val:
        return "FREE"
    return val.upper()


def _parse_flow_meta_from_credits(credits_list: Any) -> dict[str, Any] | None:
    if not isinstance(credits_list, list):
        return None
    for item in credits_list:
        if not isinstance(item, dict):
            continue
        ct = str(item.get("credit_type") or item.get("creditType") or "")
        if not ct.startswith("FLOW_META:"):
            continue
        parts = ct.split(":")
        if len(parts) < 6:
            continue
        try:
            daily = int(parts[1] or 0)
            base = int(parts[2] or 0)
            total = int(parts[3] or 0)
            reset_ts = int(parts[4] or 0)
        except (TypeError, ValueError):
            continue
        plan = str(parts[5] or "FREE")
        return {
            "daily": daily,
            "base": base,
            "total": total,
            "reset_ts": reset_ts,
            "plan": plan,
        }
    return None


def _load_flow_snapshot(flow_path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    if not flow_path.exists():
        return {}, ""
    try:
        data = json.loads(flow_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, ""
    if not isinstance(data, dict):
        return {}, ""

    scanned_at = str(data.get("scanned_at") or "")
    raw_accounts = data.get("accounts")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_accounts, list):
        entries = [x for x in raw_accounts if isinstance(x, dict)]
    elif isinstance(raw_accounts, dict):
        entries = [x for x in raw_accounts.values() if isinstance(x, dict)]

    by_email: dict[str, dict[str, Any]] = {}
    for item in entries:
        email = str(item.get("email") or "").strip().lower()
        if not email:
            continue
        try:
            total = int(item.get("credits") or 0)
        except (TypeError, ValueError):
            total = 0
        extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
        try:
            reset_ts = int(item.get("reset_timestamp") or extra.get("resetTimestamp") or 0)
        except (TypeError, ValueError):
            reset_ts = 0
        plan = str(item.get("plan") or "FREE").upper()
        by_email[email] = {
            "daily": None,
            "base": None,
            "total": total,
            "reset_ts": reset_ts,
            "plan": plan,
        }
    return by_email, scanned_at


def _load_flow_music_snapshot(music_path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    if not music_path.exists():
        return {}, ""
    try:
        data = json.loads(music_path.read_text(encoding="utf-8"))
    except Exception:
        return {}, ""
    if not isinstance(data, dict):
        return {}, ""

    scanned_at = str(data.get("scanned_at") or "")
    raw_accounts = data.get("accounts")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_accounts, list):
        entries = [x for x in raw_accounts if isinstance(x, dict)]
    elif isinstance(raw_accounts, dict):
        entries = [x for x in raw_accounts.values() if isinstance(x, dict)]

    by_email: dict[str, dict[str, Any]] = {}
    for item in entries:
        email = str(item.get("email") or "").strip().lower()
        if not email or item.get("credits") is None:
            continue
        try:
            total = int(item.get("credits"))
        except (TypeError, ValueError):
            continue
        by_email[email] = {
            "total": total,
            "plan": str(item.get("plan") or "FREE").upper(),
            "handle": str(item.get("handle") or ""),
            "aside_profile": str(item.get("aside_profile") or ""),
            "scanned_at": str(item.get("scanned_at") or scanned_at),
        }
    return by_email, scanned_at


def _extract_safe_models(quota: dict[str, Any]) -> list[dict[str, Any]]:
    raw_models = quota.get("models")
    if not isinstance(raw_models, list):
        return []
    safe: list[dict[str, Any]] = []
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        safe.append(
            {
                "name": str(m.get("name") or ""),
                "display_name": m.get("display_name"),
                "percentage": m.get("percentage"),
                "reset_time": m.get("reset_time"),
            }
        )
    return safe


def _extract_safe_groups(quota: dict[str, Any]) -> list[dict[str, Any]]:
    raw_groups = quota.get("quota_summary_groups")
    if not isinstance(raw_groups, list):
        return []
    safe_groups: list[dict[str, Any]] = []
    for g in raw_groups:
        if not isinstance(g, dict):
            continue
        raw_wins = g.get("windows") if isinstance(g.get("windows"), list) else []
        safe_wins: list[dict[str, Any]] = []
        for w in raw_wins:
            if not isinstance(w, dict):
                continue
            safe_wins.append(
                {
                    "id": str(w.get("id") or ""),
                    "percentage": w.get("percentage"),
                    "period": str(w.get("period") or ""),
                    "reset_time": w.get("reset_time"),
                    "summary_exhausted": bool(w.get("summary_exhausted", False)),
                }
            )
        safe_groups.append(
            {
                "id": str(g.get("id") or ""),
                "name": str(g.get("name") or ""),
                "models": [str(x) for x in (g.get("models") or []) if isinstance(x, str)],
                "windows": safe_wins,
            }
        )
    return safe_groups


def _detect_current_account(cdir: Path) -> tuple[str, str]:
    """Return `(current_account_id, current_email)` from local Cockpit state files."""
    cur_id = ""
    cur_email = ""

    sqlite_path = cdir / "antigravity_accounts.sqlite"
    if sqlite_path.exists():
        try:
            conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT state FROM account_index_state LIMIT 1").fetchone()
            except Exception:
                row = conn.execute("SELECT payload FROM account_index_state WHERE id = 1").fetchone()
            finally:
                conn.close()
            if row and row[0]:
                idx_obj = json.loads(row[0])
                if isinstance(idx_obj, dict):
                    cur_id = str(idx_obj.get("current_id") or "")
        except Exception:
            pass

    if not cur_id:
        idx_file = cdir / "accounts.json"
        if idx_file.exists():
            try:
                idx_obj = json.loads(idx_file.read_text(encoding="utf-8"))
                if isinstance(idx_obj, dict):
                    cur_id = str(idx_obj.get("current_account_id") or "")
            except Exception:
                pass

    cur_file = cdir / "current_account.json"
    if cur_file.exists():
        try:
            cur_obj = json.loads(cur_file.read_text(encoding="utf-8"))
            if isinstance(cur_obj, dict):
                cur_id = cur_id or str(cur_obj.get("current_account_id") or cur_obj.get("id") or "")
                cur_email = str(cur_obj.get("email") or "").strip().lower()
        except Exception:
            pass

    return cur_id, cur_email


def discover_local_agy_email(cli_dir: Path | None = None) -> str:
    """Return active local `agy` account email from oauth token file or `cli.log`."""
    base = cli_dir or AGY_CLI_DIR
    tok_file = base / "antigravity-oauth-token"
    if tok_file.exists():
        try:
            obj = json.loads(tok_file.read_text(encoding="utf-8", errors="replace"))
            email = str(obj.get("id_token_email") or "").strip().lower()
            if "@" in email:
                return email
        except Exception:
            pass
    log_file = base / "cli.log"
    if log_file.exists():
        try:
            tail = log_file.read_text(encoding="utf-8", errors="replace")[-65536:]
            matches = _AGY_LOG_EMAIL_RE.findall(tail)
            for candidate in reversed(matches):
                email = candidate.strip().lower()
                if "@" in email:
                    return email
        except Exception:
            pass
    return ""


def _parse_refresh_timestamp(line: str, now_ts: float) -> int | None:
    m = _AGY_REFRESH_RE.search(line)
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    delta = days * 86400 + hours * 3600 + mins * 60
    return int(now_ts + delta) if delta > 0 else None


def _parse_agy_group_block(block: str, now_ts: float) -> tuple[list[str], dict[str, dict[str, Any]]]:
    models: list[str] = []
    windows: dict[str, dict[str, Any]] = {}
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    active_win = ""
    for ln in lines:
        low = ln.lower()
        if low.startswith("models within this group:"):
            raw_models = ln.split(":", 1)[1]
            models = [m.strip() for m in raw_models.split(",") if m.strip()]
            continue
        if "weekly limit remaining" in low:
            active_win = "weekly"
            windows.setdefault(active_win, {"percentage": None, "reset_time": None})
            continue
        if "five hour limit remaining" in low or "5-hour limit remaining" in low:
            active_win = "5h"
            windows.setdefault(active_win, {"percentage": None, "reset_time": None})
            continue
        if active_win:
            m_pct = _AGY_PCT_RE.search(ln)
            if m_pct and windows[active_win]["percentage"] is None:
                raw_pct = m_pct.group(1) or m_pct.group(2)
                if raw_pct is not None:
                    windows[active_win]["percentage"] = round(float(raw_pct), 1)
                    continue
            if "refreshes in" in low and windows[active_win]["reset_time"] is None:
                windows[active_win]["reset_time"] = _parse_refresh_timestamp(ln, now_ts)
                continue
            if "quota available" in low:
                windows[active_win]["reset_time"] = None
    return models, windows


def parse_agy_usage_text(
    text: str,
    *,
    fallback_email: str = "",
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Parse `agy` `/usage` TUI text into a Cockpit-compatible account summary DTO."""
    if not text or ("GEMINI MODELS" not in text and "CLAUDE AND GPT MODELS" not in text):
        return None
    ts = float(now_ts if now_ts is not None else time.time())
    m_email = _AGY_EMAIL_RE.search(text)
    email = (m_email.group(1).strip().lower() if m_email else "") or fallback_email.strip().lower()
    if not email:
        return None

    gem_idx = text.find("GEMINI MODELS")
    claude_idx = text.find("CLAUDE AND GPT MODELS")
    gem_block = ""
    claude_block = ""
    if gem_idx != -1:
        end_idx = claude_idx if claude_idx > gem_idx else len(text)
        gem_block = text[gem_idx:end_idx]
    if claude_idx != -1:
        end_idx = text.find("Within each group", claude_idx)
        claude_block = text[claude_idx : end_idx if end_idx != -1 else len(text)]

    gem_models, gem_wins = _parse_agy_group_block(gem_block, ts) if gem_block else ([], {})
    claude_models, claude_wins = _parse_agy_group_block(claude_block, ts) if claude_block else ([], {})

    summary_groups: list[dict[str, Any]] = []
    models_out: list[dict[str, Any]] = []

    def _add_group(group_id: str, group_name: str, win_prefix: str, grp_models: list[str], wins: dict[str, dict[str, Any]]) -> None:
        if not wins:
            return
        win_list: list[dict[str, Any]] = []
        wk = wins.get("weekly")
        wk_exhausted = bool(wk and wk.get("percentage") is not None and float(wk["percentage"]) <= 0)
        if wk is not None:
            win_list.append(
                {
                    "id": f"{win_prefix}-weekly",
                    "percentage": wk.get("percentage"),
                    "period": "weekly",
                    "reset_time": wk.get("reset_time"),
                    "summary_exhausted": wk_exhausted,
                }
            )
        h5 = wins.get("5h")
        if h5 is not None:
            win_list.append(
                {
                    "id": f"{win_prefix}-5h",
                    "percentage": h5.get("percentage"),
                    "period": "5h",
                    "reset_time": h5.get("reset_time"),
                    "summary_exhausted": wk_exhausted,
                }
            )
        summary_groups.append(
            {
                "id": group_id,
                "name": group_name,
                "models": grp_models,
                "windows": win_list,
            }
        )
        rep_pct = (h5 or wk or {}).get("percentage")
        rep_reset = (h5 or wk or {}).get("reset_time")
        for mname in grp_models:
            models_out.append(
                {
                    "name": mname.lower(),
                    "display_name": mname,
                    "percentage": rep_pct,
                    "reset_time": rep_reset,
                }
            )

    _add_group("gemini", "Gemini", "gemini", gem_models, gem_wins)
    _add_group("3p", "Claude / GPT", "3p", claude_models, claude_wins)

    has_any_pct = any(
        w.get("percentage") is not None
        for g in summary_groups
        for w in g.get("windows") or []
    )
    if not summary_groups or not has_any_pct:
        return None

    return {
        "id": f"agy:{email}",
        "email": email,
        "name": email.split("@", 1)[0],
        "is_current": True,
        "disabled": False,
        "disabled_reason": None,
        "subscription_tier": "AGY",
        "usage_updated_at": int(ts),
        "quota_error": None,
        "models": models_out,
        "summary_groups": summary_groups,
        "flow": None,
        "flow_music": None,
    }


def save_agy_quota_cache(account_dto: dict[str, Any], cache_path: Path | None = None) -> None:
    path = cache_path or AGY_QUOTA_CACHE_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(account_dto, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_agy_quota_cache(cache_path: Path | None = None) -> dict[str, Any] | None:
    path = cache_path or AGY_QUOTA_CACHE_PATH
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) and obj.get("email") else None
    except Exception:
        return None


def _is_default_cockpit_dir(cdir: Path) -> bool:
    try:
        return cdir.resolve() == (Path.home() / ".antigravity_cockpit").resolve()
    except OSError:
        return cdir == COCKPIT_DATA_DIR


def load_cockpit_state(
    *,
    data_dir: Path | None = None,
    flow_path: Path | None = None,
    flow_music_path: Path | None = None,
    agy_cache_path: Path | None = None,
    agy_cli_dir: Path | None = None,
) -> dict[str, Any]:
    """Load local Cockpit Tools 1.5.3 account quotas and Flow/Flow Music credits cleanly."""
    cdir = data_dir or COCKPIT_DATA_DIR
    fpath = flow_path or FLOW_SNAPSHOT_PATH
    mpath = flow_music_path or FLOW_MUSIC_SNAPSHOT_PATH

    current_account_id, current_email = _detect_current_account(cdir)

    cockpit_version = ""
    srv_file = cdir / "server.json"
    if srv_file.exists():
        try:
            srv_obj = json.loads(srv_file.read_text(encoding="utf-8"))
            if isinstance(srv_obj, dict):
                cockpit_version = str(srv_obj.get("version") or "")
        except Exception:
            pass

    flow_map, flow_scanned_at = _load_flow_snapshot(fpath)
    flow_music_map, flow_music_scanned_at = _load_flow_music_snapshot(mpath)
    key_bytes = _load_aes_key(cdir)
    accounts_dir = cdir / "accounts"

    accounts: list[dict[str, Any]] = []
    cockpit_emails: set[str] = set()
    if accounts_dir.is_dir():
        for json_file in sorted(accounts_dir.glob("*.json")):
            raw = _read_account_json(json_file, key_bytes)
            if not raw:
                continue
            acc_id = str(raw.get("id") or json_file.stem)
            email = str(raw.get("email") or "").strip()
            if not email:
                continue
            email_low = email.lower()
            cockpit_emails.add(email_low)
            quota = raw.get("quota") if isinstance(raw.get("quota"), dict) else {}
            tier = _normalize_tier(quota.get("subscription_tier") or quota.get("tier_id"))
            qe_raw = raw.get("quota_error")
            quota_error = None
            if isinstance(qe_raw, dict):
                quota_error = {
                    "code": qe_raw.get("code"),
                    "message": str(qe_raw.get("message") or ""),
                    "reason": qe_raw.get("reason"),
                    "timestamp": qe_raw.get("timestamp"),
                }

            flow = flow_map.get(email_low) or _parse_flow_meta_from_credits(quota.get("credits"))
            flow_music = flow_music_map.get(email_low)
            usage_updated = raw.get("usage_updated_at") or quota.get("last_updated") or raw.get("last_used")
            is_cur = bool(
                (current_account_id and acc_id == current_account_id)
                or (not current_account_id and current_email and email_low == current_email)
            )
            if is_cur and not current_account_id:
                current_account_id = acc_id

            accounts.append(
                {
                    "id": acc_id,
                    "email": email,
                    "name": raw.get("name"),
                    "is_current": is_cur,
                    "disabled": bool(raw.get("disabled", False)),
                    "disabled_reason": raw.get("disabled_reason"),
                    "subscription_tier": tier,
                    "usage_updated_at": usage_updated,
                    "quota_error": quota_error,
                    "models": _extract_safe_models(quota),
                    "summary_groups": _extract_safe_groups(quota),
                    "flow": flow,
                    "flow_music": flow_music,
                }
            )

    if not accounts and _is_default_cockpit_dir(cdir):
        cached_agy = load_agy_quota_cache(agy_cache_path)
        local_email = discover_local_agy_email(agy_cli_dir)
        if cached_agy:
            if local_email and cached_agy.get("email", "").lower() != local_email:
                cached_agy = None
        if cached_agy:
            em_low = str(cached_agy.get("email") or "").strip().lower()
            if em_low:
                cockpit_emails.add(em_low)
                cached_agy["flow"] = flow_map.get(em_low)
                cached_agy["flow_music"] = flow_music_map.get(em_low)
            accounts = [cached_agy]
            current_account_id = str(cached_agy.get("id") or "")
            cockpit_version = "agy-cli"
            source_name = "local_agy"
        elif local_email:
            accounts = [
                {
                    "id": f"agy:{local_email}",
                    "email": local_email,
                    "name": local_email.split("@", 1)[0],
                    "is_current": True,
                    "disabled": False,
                    "disabled_reason": None,
                    "subscription_tier": "AGY",
                    "usage_updated_at": 0,
                    "quota_error": {"message": "현황판 새로고침 시 /usage 쿼터를 불러옵니다."},
                    "models": [],
                    "summary_groups": [],
                    "flow": flow_map.get(local_email),
                    "flow_music": flow_music_map.get(local_email),
                }
            ]
            current_account_id = f"agy:{local_email}"
            cockpit_version = "agy-cli"
            source_name = "local_agy"
        else:
            source_name = "local_cockpit"
    else:
        source_name = "local_cockpit"

    accounts.sort(key=lambda a: (not a["is_current"], a["email"].lower()))

    flow_total = sum(int((a["flow"] or {}).get("total") or 0) for a in accounts if a.get("flow"))
    flow_daily = sum(int((a["flow"] or {}).get("daily") or 0) for a in accounts if a.get("flow"))
    flow_base = sum(int((a["flow"] or {}).get("base") or 0) for a in accounts if a.get("flow"))
    flow_music_total = sum(int(m.get("total") or 0) for m in flow_music_map.values())
    flow_music_linked_count = len(flow_music_map)
    flow_music_extra_accounts = [
        {"email": em, **flow_music_map[em]}
        for em in sorted(flow_music_map)
        if em not in cockpit_emails
    ]
    updated_vals = [int(a["usage_updated_at"]) for a in accounts if isinstance(a.get("usage_updated_at"), (int, float)) and int(a["usage_updated_at"]) > 0]

    meta = {
        "total_accounts": len(accounts),
        "active_accounts": sum(1 for a in accounts if not a["disabled"]),
        "current_account_id": current_account_id,
        "flow_total": flow_total,
        "flow_daily": flow_daily,
        "flow_base": flow_base,
        "flow_scanned_at": flow_scanned_at,
        "flow_music_total": flow_music_total,
        "flow_music_linked_count": flow_music_linked_count,
        "flow_music_scanned_at": flow_music_scanned_at,
        "flow_music_extra_accounts": flow_music_extra_accounts,
        "latest_updated_at": max(updated_vals) if updated_vals else 0,
        "cockpit_version": cockpit_version,
        "source": source_name,
    }

    return {"ok": True, "meta": meta, "accounts": accounts}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_swarm_state(
    *,
    state_path: Path | None = None,
    limit: int = 300,
) -> dict[str, Any]:
    """Load local swarm-engine task registry and execution history read-only."""
    spath = state_path or SWARM_STATE_PATH
    empty_summary = {
        "updated_at": 0,
        "total_tasks": 0,
        "failing_tasks": 0,
        "recent_24h": 0,
        "recent_ok": 0,
        "recent_fail": 0,
    }
    if not spath.exists():
        return {"ok": True, "tasks": [], "history": [], "summary": empty_summary}

    try:
        raw_data = json.loads(spath.read_text(encoding="utf-8"))
        updated_at = int(spath.stat().st_mtime)
    except Exception:
        return {"ok": True, "tasks": [], "history": [], "summary": empty_summary}

    if not isinstance(raw_data, dict):
        return {"ok": True, "tasks": [], "history": [], "summary": empty_summary}

    descriptions = raw_data.get("descriptions")
    if not isinstance(descriptions, dict):
        descriptions = {}
    raw_tasks = raw_data.get("tasks")
    if not isinstance(raw_tasks, dict):
        raw_tasks = {}

    merged: dict[str, dict[str, Any]] = {}
    for name, desc in descriptions.items():
        tname = str(name or "").strip()
        if not tname:
            continue
        merged[tname] = {
            "name": tname,
            "description": str(desc or "").strip(),
            "last_run": None,
            "last_result": None,
            "next_run": "상시 실행 중",
            "consecutive_failures": 0,
            "skipped_reason": None,
            "report": None,
        }

    for name, rec in raw_tasks.items():
        if not isinstance(rec, dict):
            continue
        tname = str(name or "").strip()
        if not tname:
            continue
        rep = rec.get("report")
        merged[tname] = {
            "name": tname,
            "description": str(rec.get("description") or descriptions.get(tname) or "").strip(),
            "last_run": rec.get("last_run"),
            "last_result": rec.get("last_result"),
            "next_run": rec.get("next_run"),
            "consecutive_failures": _safe_int(rec.get("consecutive_failures"), 0),
            "skipped_reason": rec.get("skipped_reason"),
            "report": rep if isinstance(rep, dict) else None,
        }

    tasks = sorted(merged.values(), key=lambda item: item["name"].lower())

    raw_history = raw_data.get("history")
    history_items: list[dict[str, Any]] = []
    if isinstance(raw_history, list):
        for entry in raw_history:
            if not isinstance(entry, dict):
                continue
            exit_raw = entry.get("exit_code")
            exit_code = None if exit_raw in (None, "") else _safe_int(exit_raw, 0)
            rep = entry.get("report")
            history_items.append(
                {
                    "ts": str(entry.get("ts") or ""),
                    "task": str(entry.get("task") or ""),
                    "status": str(entry.get("status") or ""),
                    "duration_sec": _safe_float(entry.get("duration_sec"), 0.0),
                    "detail": entry.get("detail"),
                    "exit_code": exit_code,
                    "report": rep if isinstance(rep, dict) else None,
                }
            )

    # Sort newest first (ts descending, preserving reverse file order for ties)
    history_items.reverse()
    history_items.sort(key=lambda item: item["ts"], reverse=True)
    if limit > 0:
        history_items = history_items[:limit]

    now_ts = datetime.now().timestamp()
    cutoff_ts = now_ts - 86400
    visible_tasks = [t for t in tasks if t["name"] != "swarm_status_reporter"]
    failing_tasks = sum(1 for t in visible_tasks if t["consecutive_failures"] > 0)

    recent_ok = 0
    recent_fail = 0
    recent_total = 0
    for h in history_items:
        if h["task"] == "swarm_status_reporter" or not h["ts"]:
            continue
        try:
            h_ts = datetime.fromisoformat(h["ts"].replace(" ", "T")).timestamp()
        except ValueError:
            continue
        if h_ts >= cutoff_ts:
            recent_total += 1
            if h["status"] == "성공":
                recent_ok += 1
            elif h["status"] == "실패":
                recent_fail += 1

    return {
        "ok": True,
        "tasks": tasks,
        "history": history_items,
        "summary": {
            "updated_at": updated_at,
            "total_tasks": len(visible_tasks),
            "failing_tasks": failing_tasks,
            "recent_24h": recent_total,
            "recent_ok": recent_ok,
            "recent_fail": recent_fail,
        },
    }
