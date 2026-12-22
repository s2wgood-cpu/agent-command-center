"""Read-only status loader for the active fantasy-novel writing project."""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

CHAPTER_FILE_RE = re.compile(r"^(?:제)?(\d+)화_(.+)\.md$")
CHAPTERS_DIR_RE = re.compile(r"^chapters_v(\d+)$")
SNAPSHOT_HEADER_RE = re.compile(r"^##\s+(?:\d+\.\s*)?현재\s+.+?상태\s+스냅샷(?:[^\(]*\(([^)]+)\))?")
SNAPSHOT_ITEM_RE = re.compile(r"^-\s+\*\*(.+?)\*\*:\s*(.+)$")
TITLE_RE = re.compile(r"^#\s+《([^》]+)》")
TITLE_VERSION_RE = re.compile(r"\((v\d+(?:\.\d+)?)\)")
WORKLOG_ENTRY_RE = re.compile(r"^###\s+(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\s*-\s*(.+)$")
WORKLOG_CHANGE_RE = re.compile(r"^-\s*변경:\s*(.+)$")


def resolve_novel_dir(novel_dir: Path | str | None = None) -> Path:
    """Resolve the fantasy-novel project directory without hardcoding drive letters."""
    if novel_dir is not None:
        return Path(novel_dir)
    env_dir = os.environ.get("NOVEL_PROJECT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    # Default sibling directory next to agent-command-center (e.g. F:\fantasy-novel)
    return Path(__file__).resolve().parent.parent.parent / "fantasy-novel"


def _strip_md_emphasis(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).strip()


def _resolve_chapters_dir(root: Path) -> tuple[Path, int | None]:
    """Select the highest-version chapters_vN directory, falling back to chapters/ or root."""
    versioned: list[tuple[int, Path]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        m = CHAPTERS_DIR_RE.match(entry.name)
        if m:
            versioned.append((int(m.group(1)), entry))
    if versioned:
        versioned.sort(key=lambda item: item[0], reverse=True)
        ver_num, best_dir = versioned[0]
        return best_dir, ver_num
    legacy_dir = root / "chapters"
    if legacy_dir.is_dir():
        return legacy_dir, None
    return root, None


def _resolve_summary_log(root: Path, chapters_dir: Path, ver_num: int | None) -> Path:
    """Resolve the active story_summary_log markdown file."""
    candidates: list[Path] = []
    if ver_num is not None:
        candidates.extend([
            chapters_dir / f"story_summary_log_v{ver_num}.md",
            root / f"story_summary_log_v{ver_num}.md",
        ])
    candidates.extend([
        chapters_dir / "story_summary_log.md",
        root / "story_summary_log.md",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


def _parse_summary_log(log_path: Path) -> tuple[str, str, str, dict[str, str]]:
    """Extract novel title, version, snapshot label, and key state items from story_summary_log."""
    if not log_path.exists():
        return "낮은 바다의 궁수 (가제)", "", "", {}

    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return "낮은 바다의 궁수 (가제)", "", "", {}

    title = "낮은 바다의 궁수 (가제)"
    title_version = ""
    snapshot_label = ""
    snapshot: dict[str, str] = {}
    in_snapshot = False

    for raw_line in lines:
        line = raw_line.strip()
        if line.startswith("# "):
            m_title = TITLE_RE.match(line)
            if m_title and title == "낮은 바다의 궁수 (가제)":
                title = m_title.group(1).strip()
            if not title_version:
                m_ver = TITLE_VERSION_RE.search(line)
                if m_ver:
                    title_version = m_ver.group(1).strip()

        m_hdr = SNAPSHOT_HEADER_RE.match(line)
        if m_hdr:
            in_snapshot = True
            snapshot_label = (m_hdr.group(1) or "").replace("`", "").strip()
            continue

        if in_snapshot:
            if line.startswith("## ") or line == "---":
                break
            m_item = SNAPSHOT_ITEM_RE.match(line)
            if m_item:
                key = _strip_md_emphasis(m_item.group(1))
                val = _strip_md_emphasis(m_item.group(2))
                snapshot[key] = val

    if "위치" not in snapshot and "현재 위치" in snapshot:
        snapshot["위치"] = snapshot["현재 위치"]

    return title, title_version, snapshot_label, snapshot


def _resolve_novel_worklog_path(worklog_path: Path | str | None = None) -> Path | None:
    """Resolve the Obsidian fantasy-novel work log without hardcoding drive letters."""
    if worklog_path is not None:
        p = Path(worklog_path)
        return p if p.exists() else None

    env_vault = os.environ.get("OBSIDIAN_VAULT_DIR", "").strip()
    if env_vault:
        candidate = Path(env_vault).expanduser() / "작업-로그" / "프로젝트" / "fantasy-novel.md"
        if candidate.exists():
            return candidate

    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = Path(f"{letter}:/내 드라이브/Antigravity-Memory/작업-로그/프로젝트/fantasy-novel.md")
        if candidate.exists():
            return candidate
    return None


def _parse_worklog_ts(dt_raw: str) -> float:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(dt_raw, fmt).timestamp()
        except ValueError:
            continue
    return 0.0


def _load_recent_updates(
    root: Path,
    chapters_dir: Path | None = None,
    ver_num: int | None = None,
    worklog_path: Path | str | None = None,
    limit: int = 4,
) -> list[dict[str, str]]:
    """Load recent setting/revision summaries from Obsidian work log and newer local bible docs."""
    updates: list[tuple[float, dict[str, str]]] = []
    wl_path = _resolve_novel_worklog_path(worklog_path)
    if wl_path is not None:
        try:
            lines = wl_path.read_text(encoding="utf-8").splitlines()
        except Exception:
            lines = []

        in_logs = False
        current: tuple[float, dict[str, str]] | None = None

        for raw_line in lines:
            line = raw_line.strip()
            if line == "<!-- LOG_TOP -->":
                in_logs = True
                continue
            if not in_logs:
                continue
            if line == "---":
                break

            m_entry = WORKLOG_ENTRY_RE.match(line)
            if m_entry:
                if current is not None:
                    updates.append(current)
                    if len(updates) >= limit:
                        break
                dt_raw = m_entry.group(1).strip()
                current = (
                    _parse_worklog_ts(dt_raw),
                    {
                        "date": dt_raw[5:10] if len(dt_raw) >= 10 else dt_raw,
                        "full_date": dt_raw,
                        "title": m_entry.group(2).strip(),
                        "summary": "",
                    },
                )
                continue

            if current is not None:
                m_chg = WORKLOG_CHANGE_RE.match(line)
                if m_chg:
                    current[1]["summary"] = _strip_md_emphasis(m_chg.group(1))

        if current is not None and len(updates) < limit:
            updates.append(current)

    newest_worklog_ts = max((ts for ts, _ in updates), default=0.0)

    # Also check recently modified setting/plan markdown files in the active chapters dir and novel root
    ver_suffix = f"_v{ver_num}" if ver_num is not None else ""
    setting_names = [
        (f"story_plan_bible{ver_suffix}.md", "설정 바이블"),
        (f"character_relationships{ver_suffix}.md", "인물 관계·설정표"),
        (f"story_plan{ver_suffix}.md", "집필 기획안"),
        (f"story_summary_log{ver_suffix}.md", "회차 요약 로그"),
        (f"writing_rules{ver_suffix}.md", "집필 규칙"),
    ]
    active_dir = chapters_dir or (root / f"chapters{ver_suffix}" if ver_suffix else root)
    search_dirs = [active_dir, root] if active_dir != root else [root]
    local_items: list[tuple[float, dict[str, str]]] = []
    for fname, label in setting_names:
        best_mtime = 0.0
        for base_dir in search_dirs:
            fpath = base_dir / fname
            if not fpath.exists():
                continue
            try:
                mtime = float(fpath.stat().st_mtime)
                if mtime > best_mtime:
                    best_mtime = mtime
            except Exception:
                continue
        if best_mtime <= 0.0:
            continue
        if updates and best_mtime <= newest_worklog_ts + 60.0:
            continue
        dt_obj = datetime.fromtimestamp(best_mtime)
        dt_str = dt_obj.strftime("%Y-%m-%d %H:%M")
        local_items.append((
            best_mtime,
            {
                "date": dt_str[5:10],
                "full_date": dt_str,
                "title": f"{label} 수정",
                "summary": f"{fname} ({dt_obj.strftime('%H:%M')} 갱신)",
            },
        ))

    combined = local_items + updates
    combined.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in combined[:limit]]


def load_novel_status(
    novel_dir: Path | str | None = None,
    worklog_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load chapter counts, recent chapters, and current story snapshot."""
    root = resolve_novel_dir(novel_dir)
    if not root.exists():
        return {
            "ok": True,
            "available": False,
            "project_dir": str(root),
            "error": "소설 프로젝트 폴더를 찾을 수 없습니다.",
        }

    chapters_dir, ver_num = _resolve_chapters_dir(root)

    chapters: list[dict[str, Any]] = []
    for path in chapters_dir.iterdir():
        if not path.is_file():
            continue
        m = CHAPTER_FILE_RE.match(path.name)
        if not m:
            continue
        num = int(m.group(1))
        raw_title = m.group(2).replace("_", " ").strip()
        try:
            stat = path.stat()
            text = path.read_text(encoding="utf-8")
            char_count = len(re.sub(r"\s+", "", text))
            mtime_iso = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
        except Exception:
            char_count = 0
            mtime_iso = ""

        chapters.append(
            {
                "number": num,
                "title": raw_title,
                "filename": path.name,
                "char_count": char_count,
                "updated_at": mtime_iso,
            }
        )

    chapters.sort(key=lambda c: c["number"])
    latest = chapters[-1] if chapters else None
    recent = list(reversed(chapters[-5:]))
    total_chars = sum(c["char_count"] for c in chapters)

    summary_log_path = _resolve_summary_log(root, chapters_dir, ver_num)
    novel_title, title_version, snapshot_label, snapshot = _parse_summary_log(summary_log_path)
    version = title_version or (f"v{ver_num}" if ver_num is not None else "v1")
    latest_mtime = max((c["updated_at"] for c in chapters if c["updated_at"]), default="")
    recent_updates = _load_recent_updates(
        root,
        chapters_dir=chapters_dir,
        ver_num=ver_num,
        worklog_path=worklog_path,
    )

    return {
        "ok": True,
        "available": True,
        "title": novel_title,
        "version": version,
        "project_dir": str(root),
        "chapter_count": len(chapters),
        "total_chars": total_chars,
        "latest_chapter": latest,
        "recent_chapters": recent,
        "recent_updates": recent_updates,
        "snapshot_label": snapshot_label,
        "snapshot": snapshot,
        "updated_at": latest_mtime,
    }
