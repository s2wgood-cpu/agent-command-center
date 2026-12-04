"""Read-only status loader for the active fantasy-novel writing project."""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

CHAPTER_FILE_RE = re.compile(r"^(\d+)화_(.+)\.md$")
SNAPSHOT_HEADER_RE = re.compile(r"^##\s+현재\s+.+상태\s+스냅샷(?:\s*\(([^)]+)\))?")
SNAPSHOT_ITEM_RE = re.compile(r"^-\s+\*\*(.+?)\*\*:\s*(.+)$")
TITLE_RE = re.compile(r"^#\s+《([^》]+)》")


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


def _parse_summary_log(log_path: Path) -> tuple[str, str, dict[str, str]]:
    """Extract novel title, snapshot label, and key state items from story_summary_log_v4.md."""
    if not log_path.exists():
        return "낮은 바다의 궁수 (가제)", "", {}

    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return "낮은 바다의 궁수 (가제)", "", {}

    title = "낮은 바다의 궁수 (가제)"
    snapshot_label = ""
    snapshot: dict[str, str] = {}
    in_snapshot = False

    for raw_line in lines:
        line = raw_line.strip()
        if not title or title == "낮은 바다의 궁수 (가제)":
            m_title = TITLE_RE.match(line)
            if m_title:
                title = m_title.group(1).strip()

        m_hdr = SNAPSHOT_HEADER_RE.match(line)
        if m_hdr:
            in_snapshot = True
            snapshot_label = (m_hdr.group(1) or "").strip()
            continue

        if in_snapshot:
            if line.startswith("## ") or line == "---":
                break
            m_item = SNAPSHOT_ITEM_RE.match(line)
            if m_item:
                key = _strip_md_emphasis(m_item.group(1))
                val = _strip_md_emphasis(m_item.group(2))
                snapshot[key] = val

    return title, snapshot_label, snapshot


def load_novel_status(novel_dir: Path | str | None = None) -> dict[str, Any]:
    """Load chapter counts, recent chapters, and current story snapshot."""
    root = resolve_novel_dir(novel_dir)
    if not root.exists():
        return {
            "ok": True,
            "available": False,
            "project_dir": str(root),
            "error": "소설 프로젝트 폴더를 찾을 수 없습니다.",
        }

    chapters_dir = root / "chapters_v4"
    if not chapters_dir.exists():
        chapters_dir = root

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

    novel_title, snapshot_label, snapshot = _parse_summary_log(chapters_dir / "story_summary_log_v4.md")
    latest_mtime = max((c["updated_at"] for c in chapters if c["updated_at"]), default="")

    return {
        "ok": True,
        "available": True,
        "title": novel_title,
        "version": "v4",
        "project_dir": str(root),
        "chapter_count": len(chapters),
        "total_chars": total_chars,
        "latest_chapter": latest,
        "recent_chapters": recent,
        "snapshot_label": snapshot_label,
        "snapshot": snapshot,
        "updated_at": latest_mtime,
    }
