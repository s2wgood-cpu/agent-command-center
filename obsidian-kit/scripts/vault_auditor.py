#!/usr/bin/env python3
"""
vault_auditor.py - Obsidian 볼트 위생 감시 & 선택적 Discord 알림기 (Read-Only)
- 볼트 내 문서를 수정/삭제하지 않고 읽기 전용(Read-Only)으로 검사합니다.
- 고아 노드(Orphans), 규칙 위반 낱개 파일, 깨진 위키링크, v3.11+ 작업로그 규약을 점검합니다.
- DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID 환경변수가 모두 설정된 경우에만 --send 알림을 전송합니다.
"""

import argparse
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

try:
    KST = ZoneInfo("Asia/Seoul")
except Exception:
    KST = timezone(timedelta(hours=9))

# 검사 제외 폴더 (아카이브 및 비공개 격리 폴더는 고아 감시 대상에서 제외)
EXCLUDE_DIRS = {
    ".obsidian", ".trash", ".git", ".graph", "__pycache__", "node_modules",
    ".archive", ".raw_archives", "_archive", "_legacy_drafts", "아카이브", "private-vault",
}

RAW_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}_.*\.md$")
OVERSIZED_MASTER_BYTES = 50 * 1024  # 전역 활성 문서 50KB 하드 상한
WORKLOG_ROTATE_ENTRIES = 8          # v3.11+ 작업로그 Auto-Rotate 기준 (최신 8건)
WORKLOG_ROTATE_BYTES = 18 * 1024    # v3.11+ 작업로그 Auto-Rotate 기준 (18KB)
TOP_ALLOWED_WORK_FILES = {"00_작업로그_종합_인덱스.md"}


def resolve_vault_dir(vault_arg: str = "") -> Path:
    raw = vault_arg or os.environ.get("OBSIDIAN_VAULT_DIR") or str(Path.home() / "Obsidian" / "my-vault")
    return Path(raw).expanduser().resolve()


def normalize_note_key(name: str) -> str:
    """macOS NFD/NFC 정규화 및 오직 끝 .md 확장자만 안전하게 제거 (예: 5.5, 1.2 보존)."""
    s = unicodedata.normalize("NFC", name.strip())
    if s.lower().endswith(".md"):
        s = s[:-3]
    return s


def audit_vault(vault_dir: Path) -> dict:
    """옵시디언 볼트 위생 상태 검사 (읽기 전용)"""
    if not vault_dir.exists():
        return {"error": f"Vault path not found: {vault_dir}", "is_healthy": False}

    all_md_files = [
        p for p in vault_dir.rglob("*.md")
        if not any(part.startswith(".") for part in p.relative_to(vault_dir).parts)
    ]

    # 활성 검사 대상 파일 (아카이브 및 제외 폴더 제외)
    active_files = [
        p for p in all_md_files
        if not any(ex in p.relative_to(vault_dir).parts for ex in EXCLUDE_DIRS)
    ]

    # 역인덱스 구축 (O(N))
    rel_map = {}
    stem_map = defaultdict(list)
    for ap in active_files:
        rel_no_ext = normalize_note_key(str(ap.relative_to(vault_dir)).replace("\\", "/"))
        rel_map[rel_no_ext] = ap
        stem_map[normalize_note_key(ap.stem)].append(ap)

    # 모든 마크다운 파일(아카이브 포함)에서 나가는 위키링크([[...]]) 추출
    link_pattern = re.compile(r"\[\[(.*?)\]\]")
    incoming_links = {p: set() for p in active_files}

    for p in all_md_files:
        try:
            content = p.read_text(encoding="utf-8", errors="ignore")
            for m in link_pattern.findall(content):
                raw_target = m.replace("\\|", "|").split("|", 1)[0].split("#", 1)[0].strip().replace("\\", "/")
                if not raw_target:
                    continue
                rel_key = normalize_note_key(raw_target)
                if rel_key in rel_map:
                    incoming_links[rel_map[rel_key]].add(p)
                    continue
                base_key = normalize_note_key(raw_target.rsplit("/", 1)[-1])
                for ap in stem_map.get(base_key, ()):
                    incoming_links[ap].add(p)
        except Exception:
            pass

    # 1. 고아 노드 (MOC 및 인덱스 제외하고 연결 링크가 0개인 파일)
    orphan_nodes = [
        p.relative_to(vault_dir) for p, links in incoming_links.items()
        if len(links) == 0 and "MOC" not in p.parts and p.stem not in {"README", "index"}
    ]

    # 1.5. 명시적 경로 위키링크 깨짐([[폴더/문서]]) & 활성 핵심 문서 내 미분리 [이전 설정/내용] 블록 감지
    all_existing_rel = set()
    for p in vault_dir.rglob("*.md"):
        if any(part in {".obsidian", ".trash", ".git", "__pycache__"} for part in p.relative_to(vault_dir).parts):
            continue
        all_existing_rel.add(normalize_note_key(str(p.relative_to(vault_dir)).replace("\\", "/")))

    stale_dirs = {"00_Agent_Memory", "00_Admin", "00_대시보드", "규칙-및-가이드", "00_지식노트"}
    stale_block_re = re.compile(
        r"^(?:#{2,4}\s+(?:📜|📦|🏛️|📚|⚙️|🛒|📱|🦠)?\s*`?\[이전\s*(?:설정|내용)|#{2,4}\s+.*\(\`?\[이전\s*(?:설정|내용)\]\`?\)|>\s*\[!warning\]\s*\[이전\s*(?:설정|내용))",
        re.MULTILINE,
    )
    broken_path_links = []
    stale_inline_warnings = []

    for ap in active_files:
        rel_ap = ap.relative_to(vault_dir)
        txt = ap.read_text(encoding="utf-8", errors="ignore")
        for m in link_pattern.findall(txt):
            raw_target = m.replace("\\|", "|").split("|", 1)[0].split("#", 1)[0].strip().replace("\\", "/")
            if not raw_target or "/" not in raw_target or raw_target.startswith("http"):
                continue
            if any(raw_target.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".pdf", ".mp4", ".mp3", ".canvas", ".xlsx")):
                continue
            tkey = normalize_note_key(raw_target)
            if tkey not in all_existing_rel:
                broken_path_links.append(f"{rel_ap} -> [[{raw_target}]]")

        if rel_ap.parts[0] in stale_dirs or rel_ap.parts[:2] == ("작업-로그", "프로젝트"):
            if stale_block_re.search(txt):
                stale_inline_warnings.append(str(rel_ap))

    # 2. 규칙 위반 낱개 날짜 파일 및 작업-로그/ 최상단 무단 파일 검출
    fragmented_files = []
    target_check_dirs = [
        vault_dir / "작업-로그",
        vault_dir / "작업-로그" / "프로젝트",
        vault_dir / "00_Agent_Memory",
        vault_dir / "00_Admin",
        vault_dir / "00_대시보드",
        vault_dir / "규칙-및-가이드",
        vault_dir / "00_지식노트",
    ]
    for cdir in target_check_dirs:
        if cdir.exists():
            for item in cdir.iterdir():
                if not item.is_file() or item.suffix.lower() != ".md":
                    continue
                name_nfc = unicodedata.normalize("NFC", item.name)
                if cdir == vault_dir / "작업-로그" and name_nfc not in TOP_ALLOWED_WORK_FILES:
                    fragmented_files.append(item.relative_to(vault_dir))
                elif RAW_DATE_PATTERN.match(name_nfc):
                    fragmented_files.append(item.relative_to(vault_dir))

    # 3. 활성 프로젝트 작업로그 비대화(>=50KB) 및 v3.11+ 구조(유효 상태 · LOG_TOP · 최신순 · Auto-Rotate 8건/18KB) 검사
    oversized_masters = []
    worklog_order_warnings = []
    proj_dir = vault_dir / "작업-로그" / "프로젝트"
    ts_re = re.compile(r"^### (\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)", re.MULTILINE)
    if proj_dir.exists():
        for item in sorted(proj_dir.glob("*.md")):
            if not item.is_file():
                continue
            rel_item = item.relative_to(vault_dir)
            st_size = item.stat().st_size
            if st_size >= OVERSIZED_MASTER_BYTES:
                oversized_masters.append(f"{rel_item} ({st_size / 1024:.1f}KB)")
            ptxt = item.read_text(encoding="utf-8", errors="ignore")
            issues = []
            if "## 📌 현재 유효 상태" not in ptxt:
                issues.append("현재 유효 상태 섹션 누락")
            log_top_m = re.search(r"^<!-- LOG_TOP -->[ \t]*$", ptxt, re.MULTILINE)
            if not log_top_m:
                issues.append("LOG_TOP 마커 누락")
            tail_txt = ptxt[log_top_m.end():] if log_top_m else ptxt
            entry_cnt = len(re.findall(r"^### ", tail_txt, re.MULTILINE))
            if entry_cnt > WORKLOG_ROTATE_ENTRIES:
                issues.append(f"Auto-Rotate 최신 {WORKLOG_ROTATE_ENTRIES}건 초과({entry_cnt}건)")
            if st_size > WORKLOG_ROTATE_BYTES and entry_cnt > 1:
                issues.append(f"Auto-Rotate 18KB 초과({st_size / 1024:.1f}KB)")
            stamps = ts_re.findall(tail_txt)
            for a, b in zip(stamps, stamps[1:]):
                if a < b:
                    issues.append(f"최신순(Top-Down) 역전({a} < {b})")
                    break
            if issues:
                worklog_order_warnings.append(f"{rel_item} ({', '.join(issues)})")

    return {
        "vault_dir": str(vault_dir),
        "timestamp": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "total_files": len(all_md_files),
        "active_files": len(active_files),
        "archived_files": len(all_md_files) - len(active_files),
        "orphan_nodes": [str(p) for p in sorted(orphan_nodes)],
        "fragmented_files": [str(p) for p in sorted(fragmented_files)],
        "oversized_masters": oversized_masters,
        "broken_path_links": sorted(broken_path_links),
        "stale_inline_warnings": sorted(stale_inline_warnings),
        "worklog_order_warnings": sorted(worklog_order_warnings),
        "is_healthy": (
            len(orphan_nodes) == 0
            and len(fragmented_files) == 0
            and len(broken_path_links) == 0
            and len(stale_inline_warnings) == 0
            and len(oversized_masters) == 0
            and len(worklog_order_warnings) == 0
        ),
    }


def send_discord_alert(result: dict, token: str, channel_id: str, always: bool = False) -> bool:
    """디스코드 임베드 알림 전송 (선택적 환경변수 사용)"""
    if not token or not channel_id:
        print("[WARN] DISCORD_BOT_TOKEN or DISCORD_CHANNEL_ID missing. Skipping alert.", file=sys.stderr)
        return False

    is_healthy = result.get("is_healthy", False)
    if is_healthy and not always:
        print("[INFO] Vault is 100% healthy. Notification skipped.")
        return True

    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
    }

    if is_healthy:
        color = 0x2ECC71  # 녹색
        title = "🌿 [Obsidian] 볼트 위생 정기 점검 — 완전 무결 (정상)"
        description = (
            f"**점검 시각**: `{result['timestamp']}`\n"
            f"• **활성 관리 노드**: `{result['active_files']}개`\n"
            f"• **안전 보존 아카이브**: `{result['archived_files']}개`\n"
            f"• **고아 노드**: `0개` (100% 연결 완료)\n"
            f"• **미병합 낱개 파일**: `0개`\n\n"
            f"✨ 모든 문서가 상위 MOC 및 마스터 문서와 완벽하게 연결되어 있습니다."
        )
        fields = []
    else:
        color = 0xE74C3C  # 빨간색
        title = "⚠️ [Obsidian] 볼트 위생 경고 — 미연결/낱개 파일 감지!"
        description = (
            f"**점검 시각**: `{result['timestamp']}`\n"
            f"옵시디언 볼트에 마스터에 합쳐지지 않은 낱개 파일이나 고아 노드가 감지되었습니다.\n"
            f"확인 후 해당 주제의 마스터 문서로 편입을 권장합니다."
        )
        fields = []

        if result["orphan_nodes"]:
            orphan_list = "\n".join(f"• `{p}`" for p in result["orphan_nodes"][:15])
            if len(result["orphan_nodes"]) > 15:
                orphan_list += f"\n*...외 {len(result['orphan_nodes']) - 15}개 더 있음*"
            fields.append({
                "name": f"❌ 고아 노드 ({len(result['orphan_nodes'])}개)",
                "value": orphan_list,
                "inline": False,
            })

        if result["fragmented_files"]:
            frag_list = "\n".join(f"• `{p}`" for p in result["fragmented_files"][:15])
            if len(result["fragmented_files"]) > 15:
                frag_list += f"\n*...외 {len(result['fragmented_files']) - 15}개 더 있음*"
            fields.append({
                "name": f"⚠️ 미병합 낱개 파일 ({len(result['fragmented_files'])}개)",
                "value": frag_list,
                "inline": False,
            })

        if result.get("broken_path_links"):
            brk_list = "\n".join(f"• `{p}`" for p in result["broken_path_links"][:15])
            fields.append({
                "name": f"🔗 깨진 위키링크 ({len(result['broken_path_links'])}개)",
                "value": brk_list,
                "inline": False,
            })

        if result.get("stale_inline_warnings"):
            st_list = "\n".join(f"• `{p}`" for p in result["stale_inline_warnings"][:10])
            fields.append({
                "name": f"📦 미분리 [이전 설정/내용] 블록 ({len(result['stale_inline_warnings'])}개)",
                "value": st_list,
                "inline": False,
            })

        if result.get("oversized_masters"):
            over_list = "\n".join(f"• `{p}`" for p in result["oversized_masters"][:10])
            fields.append({
                "name": f"📦 비대화 프로젝트 로그 (>=50KB, {len(result['oversized_masters'])}개)",
                "value": over_list,
                "inline": False,
            })

        if result.get("worklog_order_warnings"):
            ord_list = "\n".join(f"• `{p}`" for p in result["worklog_order_warnings"][:10])
            fields.append({
                "name": f"🔀 v3.11 최신순/상태규약 위반 ({len(result['worklog_order_warnings'])}개)",
                "value": ord_list,
                "inline": False,
            })

    embed = {
        "title": title,
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {
            "text": "Antigravity Vault Hygiene Auditor v2.5 • Read-Only Safe Mode"
        },
    }

    payload = {"embeds": [embed]}

    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            if res.status in (200, 204):
                print(f"[SUCCESS] Discord notification sent successfully to channel {channel_id}")
                return True
            print(f"[ERROR] Discord API returned {res.status}", file=sys.stderr)
            return False
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
        print(f"[ERROR] Failed to send Discord message: {e}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description="Obsidian Vault Hygiene Auditor")
    parser.add_argument("--vault", default="", help="Vault path (default OBSIDIAN_VAULT_DIR or ~/Obsidian/my-vault)")
    parser.add_argument("--send", action="store_true", help="Send alert to Discord if DISCORD_BOT_TOKEN & DISCORD_CHANNEL_ID are set")
    parser.add_argument("--always-send", action="store_true", help="Send notification even if vault is healthy")
    args = parser.parse_args()

    vault_dir = resolve_vault_dir(args.vault)
    result = audit_vault(vault_dir)
    if result.get("error"):
        print(f"[ERROR] {result['error']}", file=sys.stderr)
        sys.exit(2)

    print("=" * 60)
    print(f" Obsidian Vault Audit Report - {result.get('timestamp')}")
    print("=" * 60)
    print(f"Total Markdown Files : {result.get('total_files')}")
    print(f"Active Files         : {result.get('active_files')}")
    print(f"Archived Files       : {result.get('archived_files')}")
    print(f"Orphan Nodes         : {len(result.get('orphan_nodes', []))}")
    print(f"Fragmented Files     : {len(result.get('fragmented_files', []))}")
    print(f"Broken Path Links    : {len(result.get('broken_path_links', []))}")
    print(f"Stale Inline Blocks  : {len(result.get('stale_inline_warnings', []))}")
    print(f"Oversized Masters    : {len(result.get('oversized_masters', []))}")
    print(f"Worklog v3.11 Order  : {len(result.get('worklog_order_warnings', []))}")
    print(f"Health Status        : {'100% HEALTHY' if result.get('is_healthy') else 'ACTION REQUIRED'}")
    print("=" * 60)

    if result.get("orphan_nodes"):
        print("\n[Orphan Nodes]")
        for p in result["orphan_nodes"]:
            print(f" - {p}")

    if result.get("fragmented_files"):
        print("\n[Fragmented Files]")
        for p in result["fragmented_files"]:
            print(f" - {p}")

    if result.get("broken_path_links"):
        print("\n[Broken Path Links]")
        for p in result["broken_path_links"]:
            print(f" - {p}")

    if result.get("stale_inline_warnings"):
        print("\n[Stale Inline Blocks]")
        for p in result["stale_inline_warnings"]:
            print(f" - {p}")

    if result.get("oversized_masters"):
        print("\n[Oversized Masters]")
        for p in result["oversized_masters"]:
            print(f" - {p}")

    if result.get("worklog_order_warnings"):
        print("\n[Worklog v3.11 Order/Snapshot Warnings]")
        for p in result["worklog_order_warnings"]:
            print(f" - {p}")

    if args.send:
        token = os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN") or ""
        channel_id = os.getenv("DISCORD_CHANNEL_ID") or ""
        send_discord_alert(result, token, channel_id, always=args.always_send)

    sys.exit(0 if result.get("is_healthy") else 1)


if __name__ == "__main__":
    main()
