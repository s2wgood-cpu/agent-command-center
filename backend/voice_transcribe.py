"""Voice -> text transcription for the composer mic button (Gemini)."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_GEMINI_KEY_ATTEMPTS = 3
ALLOWED_AUDIO_MIME = {
    "audio/webm",
    "audio/ogg",
    "audio/mp4",
    "audio/mpeg",
    "audio/wav",
    "audio/x-wav",
    "audio/aac",
    "audio/flac",
}
TRANSCRIBE_MODELS = ("gemini-3.5-transcribe", "gemini-transcribe-1")
REQUEST_TIMEOUT_SEC = 10.0
GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PROMPT = (
    "다음 음성을 한국어 받아쓰기로 그대로 전사해. 말한 내용만 출력하고 설명·따옴표·머리말은 붙이지 마. "
    "에이전트 이름(agy, herdr, muse, pickle 등)과 영어 기술 용어는 원문 철자로 적어. "
    "음성이 없거나 알아들을 수 없으면 빈 문자열만 출력해."
)


class VoiceError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _is_paid_gemini_key_entry(entry: dict[str, Any]) -> bool:
    """Return True if a key entry looks like a paid/Tier 1 billing key."""
    marker = " ".join(
        str(entry.get(field) or "")
        for field in ("name", "label", "tier", "note", "account")
    ).lower()
    return any(tok in marker for tok in ("tier 1", "tier1", "paid"))


def _read_gemini_free_keys(keys_path: Path | None = None) -> list[tuple[str, str]]:
    """Load deduplicated Gemini API keys from env vars or optional local config."""
    allow_paid = (
        os.environ.get("ACC_ALLOW_PAID_GEMINI", "").strip() == "1"
        or os.environ.get("RELAY_ALLOW_PAID_GEMINI", "").strip() == "1"
    )
    collected: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(label: str, key: str) -> None:
        clean_key = key.strip()
        if not clean_key or clean_key in seen:
            return
        seen.add(clean_key)
        collected.append((label.strip() or "gemini", clean_key))

    for env_name in ("GEMINI_FREE_KEYS", "GEMINI_API_KEYS"):
        raw_multi = os.environ.get(env_name, "").strip()
        if not raw_multi:
            continue
        for idx, token in enumerate(re.split(r"[,;\n]+", raw_multi), 1):
            item = token.strip()
            if not item:
                continue
            if "=" in item:
                lbl, val = item.split("=", 1)
                _add(lbl, val)
            elif ":" in item:
                lbl, val = item.split(":", 1)
                _add(lbl, val)
            else:
                _add(f"env#{idx}", item)

    env_single = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_single:
        _add("env", env_single)

    env_path = os.environ.get("GEMINI_KEYS_PATH", "").strip()
    default_path = Path.home() / ".config" / "agent-command-center" / "gemini_keys.json"
    path = keys_path or (Path(env_path).expanduser() if env_path else default_path)
    if path.exists():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("Failed to read Gemini keys from %s: %s", path, exc)
            return collected

        try:
            raw = json.loads(text)
        except ValueError:
            raw = None

        if raw is not None:
            entries: list[Any] = []
            if isinstance(raw, dict) and isinstance(raw.get("gemini_api_keys"), list):
                entries = list(raw["gemini_api_keys"])
            elif isinstance(raw, list):
                entries = list(raw)

            for idx, item in enumerate(entries, 1):
                if isinstance(item, dict):
                    if not allow_paid and _is_paid_gemini_key_entry(item):
                        continue
                    val = str(item.get("key") or item.get("api_key") or "").strip()
                    lbl = str(item.get("name") or item.get("label") or item.get("account") or f"gemini#{idx}")
                    _add(lbl, val)
                elif isinstance(item, str):
                    _add(f"gemini#{idx}", item)
        else:
            for idx, line in enumerate(text.splitlines(), 1):
                clean = line.strip()
                if not clean or clean.startswith("#"):
                    continue
                _add(f"file#{idx}", clean)

    return collected


def decode_audio(payload: dict[str, Any]) -> tuple[bytes, str]:
    mime = str(payload.get("mime_type") or "").split(";")[0].strip().lower()
    if mime not in ALLOWED_AUDIO_MIME:
        raise VoiceError(f"지원하지 않는 오디오 형식: {mime or '없음'}", 415)
    raw = str(payload.get("audio_base64") or "")
    if not raw:
        raise VoiceError("오디오 데이터가 비어 있음")
    if len(raw) > MAX_AUDIO_BYTES * 4 // 3 + 16:
        raise VoiceError("오디오가 너무 큼 (최대 8MB)", 413)
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise VoiceError("base64 디코딩 실패")
    if not data or len(data) > MAX_AUDIO_BYTES:
        raise VoiceError("오디오 크기가 올바르지 않음", 413)
    return data, mime


def transcribe_sync(audio: bytes, mime: str, *, models: tuple[str, ...] = TRANSCRIBE_MODELS) -> str:
    keys = _read_gemini_free_keys()
    if not keys:
        raise VoiceError("사용 가능한 Gemini API 키가 없음 (GEMINI_API_KEY 또는 GEMINI_FREE_KEYS 설정 필요)", 503)
    body = {
        "contents": [
            {
                "parts": [
                    {"text": PROMPT},
                    {"inline_data": {"mime_type": mime, "data": base64.b64encode(audio).decode("ascii")}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0},
    }
    last_err = "알 수 없는 오류"
    for model in models:
        for label, key in keys[:MAX_GEMINI_KEY_ATTEMPTS]:
            try:
                resp = httpx.post(
                    GEMINI_ENDPOINT.format(model=model),
                    headers={"x-goog-api-key": key},
                    json=body,
                    timeout=REQUEST_TIMEOUT_SEC,
                )
            except httpx.HTTPError as exc:
                last_err = f"{type(exc).__name__}"
                log.warning("voice transcribe network error (%s/%s): %s", model, label, last_err)
                break  # Move to next model if this model/endpoint times out or fails transport
            if resp.status_code == 200:
                try:
                    parts = resp.json()["candidates"][0]["content"]["parts"]
                    return "".join(str(p.get("text", "")) for p in parts).strip()
                except (KeyError, IndexError, TypeError, ValueError):
                    return ""
            last_err = f"HTTP {resp.status_code}"
            log.warning("voice transcribe failed (%s/%s): %s", model, label, last_err)
            if resp.status_code not in (429, 500, 502, 503, 504):
                break
    raise VoiceError(f"전사 실패: {last_err}", 502)
