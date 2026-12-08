"""Read-only status loader for flow-music generated audio tracks."""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".ogg"}
TRACK_FILE_RE = re.compile(
    r"^(\d{4})(\d{2})(\d{2})_(\d+)_([^_]+)_(.+)\.(mp3|wav|flac|m4a|ogg)$",
    re.IGNORECASE,
)

PRESET_LABELS_KO: dict[str, str] = {
    "focus": "집중·코딩",
    "sleep": "수면·입면",
    "healing": "불안 완화",
    "drive-calm": "도심 주행",
    "drive-upbeat": "장거리 주행",
    "creative": "창의·영감",
    "workout": "운동·러닝",
    "cafe": "카페·라운지",
    "city-pop": "시티팝",
    "custom": "커스텀",
}


def resolve_flow_music_dir(flow_music_dir: Path | str | None = None) -> Path:
    """Resolve the flow-music project directory without hardcoding drive letters."""
    if flow_music_dir is not None:
        return Path(flow_music_dir)
    env_dir = os.environ.get("FLOW_MUSIC_PROJECT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    # Default sibling directory next to agent-command-center (e.g. F:\flow-music)
    return Path(__file__).resolve().parent.parent.parent / "flow-music"


def _read_sidecar_created_at(audio_path: Path) -> str:
    """Read created_at from a matching JSON sidecar if present."""
    json_path = audio_path.with_suffix(".json")
    if not json_path.exists():
        return ""
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        val = str(data.get("created_at") or "").strip()
        return val
    except Exception:
        return ""


def load_flow_music_status(flow_music_dir: Path | str | None = None) -> dict[str, Any]:
    """Scan flow-music/output and aggregate track counts by date and preset."""
    root = resolve_flow_music_dir(flow_music_dir)
    if not root.exists():
        return {
            "ok": True,
            "available": False,
            "project_dir": str(root),
            "error": "플로우 뮤직 프로젝트 폴더를 찾을 수 없습니다.",
        }

    output_dir = root / "output"
    if not output_dir.exists():
        return {
            "ok": True,
            "available": True,
            "project_dir": str(root),
            "total_tracks": 0,
            "today_count": 0,
            "updated_at": "",
            "by_date": [],
            "by_preset": [],
            "recent_tracks": [],
        }

    tracks: list[dict[str, Any]] = []
    for path in output_dir.iterdir():
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue

        try:
            stat = path.stat()
            mtime_iso = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
        except Exception:
            mtime_iso = ""

        m = TRACK_FILE_RE.match(path.name)
        if m:
            date_str = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            seq = int(m.group(4))
            preset = m.group(5).strip().lower()
            title = m.group(6).strip()
        else:
            created_at = _read_sidecar_created_at(path)
            date_str = created_at[:10] if len(created_at) >= 10 else (mtime_iso[:10] if len(mtime_iso) >= 10 else "unknown")
            seq = 0
            preset = "custom"
            title = path.stem

        tracks.append(
            {
                "date": date_str,
                "seq": seq,
                "preset": preset,
                "preset_label": PRESET_LABELS_KO.get(preset, preset),
                "title": title,
                "filename": path.name,
                "updated_at": mtime_iso,
            }
        )

    tracks.sort(key=lambda t: (t["date"], t["seq"], t["filename"]))

    date_totals: dict[str, int] = defaultdict(int)
    date_presets: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    preset_totals: dict[str, int] = defaultdict(int)

    for tr in tracks:
        date_totals[tr["date"]] += 1
        date_presets[tr["date"]][tr["preset"]] += 1
        preset_totals[tr["preset"]] += 1

    by_date = [
        {
            "date": d,
            "count": date_totals[d],
            "presets": [
                {
                    "preset": p,
                    "label": PRESET_LABELS_KO.get(p, p),
                    "count": cnt,
                }
                for p, cnt in sorted(date_presets[d].items(), key=lambda x: (-x[1], x[0]))
            ],
        }
        for d in sorted(date_totals.keys(), reverse=True)
    ]

    by_preset = [
        {
            "preset": p,
            "label": PRESET_LABELS_KO.get(p, p),
            "count": cnt,
        }
        for p, cnt in sorted(preset_totals.items(), key=lambda x: (-x[1], x[0]))
    ]

    today_str = datetime.now().strftime("%Y-%m-%d")
    today_count = date_totals.get(today_str, 0)
    latest_mtime = max((t["updated_at"] for t in tracks if t["updated_at"]), default="")
    recent_tracks = list(reversed(tracks[-4:]))

    return {
        "ok": True,
        "available": True,
        "project_dir": str(root),
        "total_tracks": len(tracks),
        "today_count": today_count,
        "updated_at": latest_mtime,
        "by_date": by_date,
        "by_preset": by_preset,
        "recent_tracks": recent_tracks,
    }
