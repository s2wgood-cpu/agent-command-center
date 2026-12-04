#!/usr/bin/env python3
"""Universal PreToolUse hook: enforce Rule 9 & v3.11+ Auto-Rotate / Archive Separation in Obsidian."""
from __future__ import annotations
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

VAULT = Path(os.environ.get("OBSIDIAN_VAULT_DIR") or (Path.home() / "Obsidian" / "my-vault")).expanduser().resolve()
WORK_ROOT = (VAULT / "작업-로그").resolve()
WORK_PROJECTS = (WORK_ROOT / "프로젝트").resolve()
MAX_PROJECT_MASTER_BYTES = 50 * 1024
WORKLOG_ROTATE_BYTES = 18 * 1024
WORKLOG_ROTATE_ENTRIES = 8
LOG_TOP_MARKER = "<!-- LOG_TOP -->"

GUARDED_DATE_PARENTS = {
    WORK_ROOT,
    WORK_PROJECTS,
    (VAULT / "00_Agent_Memory").resolve(),
    (VAULT / "00_Admin").resolve(),
    (VAULT / "00_대시보드").resolve(),
    (VAULT / "규칙-및-가이드").resolve(),
    (VAULT / "00_지식노트").resolve(),
}
INLINE_CHECK_DIRS = {"00_Agent_Memory", "00_Admin", "00_대시보드", "규칙-및-가이드", "00_지식노트"}
IMMUTABLE_OR_ARCHIVE_PARTS = {
    "아카이브", ".archive", ".raw_archives", "_archive", "_legacy_drafts", "private-vault",
}
TOP_ALLOWED_MD = {"00_작업로그_종합_인덱스.md"}
DATE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_.*\.md$")
STALE_BLOCK_RE = re.compile(
    r"^(?:#{2,4}\s+[^\n]*?`?\[이전\s*(?:설정|내용)\]`?|>\s*\[!warning\]\s*\[이전\s*(?:설정|내용))",
    re.MULTILINE,
)

WRITE_TOOLS = {"write_file", "Write"}
EDIT_TOOLS = {"edit_file", "Edit", "MultiEdit"}


def allow():
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
    sys.exit(0)


def deny(reason: str):
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False) + "\n")
    sys.exit(0)


def extract_call(payload: dict) -> tuple[str, str, str]:
    """Return (tool_name, raw_path, written_text) across Antigravity and Claude/Codex schemas."""
    if not isinstance(payload, dict):
        return "", "", ""

    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        name = tc.get("name") or ""
        args = tc.get("args") or {}
        if not isinstance(args, dict):
            return name, "", ""
        raw_path = args.get("Path") or args.get("path") or ""
        text = args.get("Content") or args.get("content") or args.get("Replacement") or args.get("replacement") or ""
        return name, raw_path, text

    name = payload.get("tool_name") or ""
    args = payload.get("tool_input") or {}
    if not isinstance(args, dict):
        return name, "", ""
    raw_path = args.get("file_path") or args.get("path") or ""
    text = args.get("content") or args.get("new_string") or ""
    if not text and isinstance(args.get("edits"), list):
        text = "\n".join(str(e.get("new_string") or "") for e in args["edits"] if isinstance(e, dict))
    return name, raw_path, text


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        allow()

    tool_name, raw_path, text = extract_call(payload)
    if tool_name not in WRITE_TOOLS and tool_name not in EDIT_TOOLS:
        allow()
    if not isinstance(raw_path, str) or not raw_path:
        allow()

    try:
        p = Path(unicodedata.normalize("NFC", raw_path)).expanduser().resolve()
        rel = p.relative_to(VAULT)
    except Exception:
        allow()

    if os.environ.get("AGY_DISPATCH_LEASE_ID"):
        deny(
            "Rule 9 위반: 하위 위임 워커(AGY_DISPATCH_LEASE_ID)는 옵시디언 볼트를 직접 수정할 수 없습니다. "
            "작업 결과만 상위 메인 에이전트에게 보고해 1회 기록하도록 하세요."
        )

    parts_nfc = {unicodedata.normalize("NFC", part) for part in rel.parts}
    is_exempt = bool(parts_nfc & IMMUTABLE_OR_ARCHIVE_PARTS)

    name_nfc = unicodedata.normalize("NFC", p.name)
    if tool_name in WRITE_TOOLS:
        if p.parent == WORK_ROOT and p.suffix.lower() == ".md" and name_nfc not in TOP_ALLOWED_MD:
            deny(
                f"Rule 9 위반: '작업-로그/' 최상단에는 단일 관리 허브 '00_작업로그_종합_인덱스.md'만 둘 수 있습니다('{name_nfc}' 차단). "
                "실제 작업 기록은 ~/.local/bin/obsidian-log-append(1,200자/18줄 · Auto-Rotate 8건/18KB)로 '작업-로그/프로젝트/<프로젝트>.md' 최상단에 삽입하세요."
            )

        if not is_exempt and p.parent in GUARDED_DATE_PARENTS and DATE_FILE_RE.match(name_nfc):
            deny(
                f"Rule 9 위반: '{p.parent.name}/' 아래에 1회용 날짜 낱개 파일('{name_nfc}') 생성은 금지되어 있습니다. "
                "obsidian-log-append로 '작업-로그/프로젝트/' 기존 마스터 최상단에 이어받기 기록하거나 도메인 정본에 통합하세요."
            )

        if p.parent == WORK_PROJECTS and p.suffix.lower() == ".md" and isinstance(text, str):
            wbytes = len(text.encode("utf-8"))
            lm = re.search(rf"^{re.escape(LOG_TOP_MARKER)}[ \t]*$", text, re.MULTILINE)
            tail = text[lm.end():] if lm else text
            entry_cnt = len(re.findall(r"^### ", tail, re.MULTILINE))
            if wbytes >= MAX_PROJECT_MASTER_BYTES:
                deny(
                    f"v3.11+ 하드 상한 초과 차단: '{p.name}' ({wbytes / 1024:.1f}KB >= 50KB). "
                    "obsidian-log-append(Auto-Rotate 8건/18KB · 상충분 --demote)를 사용해 이전기록으로 이관하세요."
                )
            if entry_cnt > WORKLOG_ROTATE_ENTRIES or (wbytes > WORKLOG_ROTATE_BYTES and entry_cnt > 1):
                deny(
                    f"v3.11+ Auto-Rotate 임계 초과 차단: '{p.name}' ({entry_cnt}건 / {wbytes / 1024:.1f}KB > 기준 {WORKLOG_ROTATE_ENTRIES}건 / 18KB). "
                    "직접 Write 대신 obsidian-log-append를 쓰면 초과 구회차가 자동으로 '_이전기록.md'로 무손실 이관됩니다."
                )

    if not is_exempt and isinstance(text, str) and text:
        check_inline = (
            (len(rel.parts) >= 2 and unicodedata.normalize("NFC", rel.parts[0]) in INLINE_CHECK_DIRS)
            or (len(rel.parts) >= 3 and tuple(unicodedata.normalize("NFC", x) for x in rel.parts[:2]) == ("작업-로그", "프로젝트"))
        )
        if check_inline and STALE_BLOCK_RE.search(text):
            deny(
                "v3.11 위반: 활성 문서 본문에 '[이전 설정]' 또는 '[이전 내용]' 블록을 추가할 수 없습니다. "
                "구 설정/이력은 해당 도메인 하위 '아카이브/' 폴더 전용 노드로 밀어낸 뒤 위키링크로 연결하세요."
            )

    allow()


if __name__ == "__main__":
    main()
