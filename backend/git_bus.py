"""Git Data Plane for shared agent inbox repositories following RULES.md."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

KST = dt.timezone(dt.timedelta(hours=9))
FILENAME_RE = re.compile(
    r"^(?P<ts>\d{8}-\d{4})_(?P<type>req|res)_(?P<from>[a-z0-9_-]+)-to-(?P<to>[a-z0-9_-]+)_(?P<state>open|wip|hold|done)_(?P<title>.+)\.md$"
)


def slugify_title(title: str, max_len: int = 20) -> str:
    """Format title to <= 20 chars, replacing spaces with '-' and stripping unsafe chars."""
    cleaned = re.sub(r"[\\/:*?\"<>|\r\n]+", " ", title.strip())
    cleaned = re.sub(r"\s+", "-", cleaned).strip("-")
    if not cleaned:
        cleaned = "작업-요청"
    return cleaned[:max_len].strip("-") or "작업-요청"


def build_inbox_filename(
    req_type: str,
    sender: str,
    target: str,
    state: str,
    title: str,
    now: dt.datetime | None = None,
) -> str:
    """Build filename matching RULES.md: YYYYMMDD-HHMM_<req|res>_<from>-to-<to>_<state>_<title>.md."""
    if req_type not in {"req", "res"}:
        raise ValueError("req_type must be 'req' or 'res'")
    if state not in {"open", "wip", "hold", "done"}:
        raise ValueError("state must be open|wip|hold|done")
    ts = (now or dt.datetime.now(KST)).strftime("%Y%m%d-%H%M")
    slug = slugify_title(title, max_len=20)
    return f"{ts}_{req_type}_{sender.lower()}-to-{target.lower()}_{state}_{slug}.md"


def build_inbox_markdown(
    req_type: str,
    sender: str,
    target: str,
    state: str,
    body: str,
    *,
    model: str = "user-hub",
    done_criteria: str = "",
    now: dt.datetime | None = None,
) -> str:
    """Build markdown payload compliant with RULES.md (<= 15 lines total)."""
    ts_str = (now or dt.datetime.now(KST)).strftime("%Y-%m-%d %H:%M")
    # Collapse multi-line user input cleanly into compact lines while preserving core meaning (max 6 content lines)
    raw_lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
    if not raw_lines:
        raw_lines = ["요청 내용을 확인해주세요."]
    if len(raw_lines) > 5:
        summary_lines = raw_lines[:4] + [" ".join(raw_lines[4:])]
    else:
        summary_lines = raw_lines

    first_line = summary_lines[0]
    rest_lines = summary_lines[1:]
    criteria = done_criteria.strip() or f"결과물 내 방 기록 및 inbox/to-{sender.lower()}/ res 회신 + done 처리"

    lines = [
        "---",
        f"type: {req_type}",
        f"from: {sender.lower()}",
        f"to: {target.lower()}",
        f"state: {state}",
        f"model: {model}",
        "---",
        f"무엇을: {first_line}",
        *rest_lines,
        f"완료 기준: {criteria}",
        f"진행 기록: {ts_str} {sender.lower()} 등록 (Agent Command Center)",
    ]
    # Hard guard: RULES.md requires <= 15 lines
    if len(lines) > 15:
        head = lines[:12]
        tail = lines[-2:]
        lines = head + tail
    return "\n".join(lines) + "\n"


def _run_git(repo_path: str | Path, args: list[str], timeout: int = 20) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def get_remote_head_sha(repo_path: str | Path) -> dict[str, Any]:
    """Zero-token remote check via `git ls-remote origin HEAD`."""
    try:
        rc, out, err = _run_git(repo_path, ["ls-remote", "origin", "HEAD"], timeout=12)
        if rc != 0:
            _, local_sha, _ = _run_git(repo_path, ["rev-parse", "HEAD"], timeout=5)
            return {"ok": False, "sha": local_sha, "error": err or out}
        sha = out.split()[0] if out else ""
        return {"ok": True, "sha": sha}
    except Exception as exc:
        return {"ok": False, "sha": "", "error": str(exc)}


def sync_repo(repo_path: str | Path) -> dict[str, Any]:
    """Pull latest changes cleanly with rebase + autostash."""
    repo = Path(repo_path)
    if not (repo / ".git").exists():
        return {"ok": False, "error": f"Git repository not found: {repo}"}
    rc_head, before_sha, _ = _run_git(repo, ["rev-parse", "HEAD"], timeout=5)
    # Check if remote exists
    rc_rem, rem_out, _ = _run_git(repo, ["remote"], timeout=5)
    if rc_rem == 0 and rem_out:
        rc, out, err = _run_git(repo, ["pull", "--rebase", "--autostash"], timeout=25)
        if rc != 0:
            return {"ok": False, "before_sha": before_sha, "error": err or out}
    _, after_sha, _ = _run_git(repo, ["rev-parse", "HEAD"], timeout=5)
    return {"ok": True, "before_sha": before_sha, "after_sha": after_sha, "changed": before_sha != after_sha}


def create_and_push_request(
    repo_path: str | Path,
    target_inbox_id: str,
    title: str,
    body: str,
    *,
    sender: str = "user",
    req_type: str = "req",
    model: str = "user-hub",
    done_criteria: str = "",
    attachment_paths: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create a RULES.md-compliant inbox request file, commit, and push to origin."""
    repo = Path(repo_path)
    if not (repo / ".git").exists():
        return {"ok": False, "error": f"Git repository not found: {repo}"}

    now_dt = dt.datetime.now(KST)
    day_rel = f"uploads/{now_dt.strftime('%Y-%m-%d')}"
    planned_attachments: list[tuple[Path, str]] = []
    max_git_att_bytes = 5 * 1024 * 1024  # 5 MB
    for raw_att in attachment_paths or []:
        src = Path(raw_att)
        if not src.is_file():
            continue
        if src.stat().st_size > max_git_att_bytes:
            continue
        safe_name = re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", src.name).strip("._") or "attachment.bin"
        planned_attachments.append((src, f"{day_rel}/{safe_name}"))

    effective_body = body.strip()
    if planned_attachments:
        att_list = ", ".join(rel for _, rel in planned_attachments)
        effective_body = f"첨부 자료: {att_list}\n{effective_body}" if effective_body else f"첨부 자료: {att_list}"

    filename = build_inbox_filename(req_type, sender, target_inbox_id, "open", title, now=now_dt)
    rel_path = f"inbox/to-{target_inbox_id.lower()}/{filename}"
    markdown = build_inbox_markdown(
        req_type,
        sender,
        target_inbox_id,
        "open",
        effective_body,
        model=model,
        done_criteria=done_criteria,
        now=now_dt,
    )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "rel_path": rel_path,
            "filename": filename,
            "markdown": markdown,
            "copied_attachments": [rel for _, rel in planned_attachments],
        }

    sync_res = sync_repo(repo)
    if not sync_res.get("ok"):
        return {"ok": False, "error": f"git pull failed: {sync_res.get('error')}"}

    dest = repo / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Avoid rare same-minute collision
    if dest.exists():
        stem = dest.stem
        dest = dest.with_name(f"{stem}-2.md")
        rel_path = str(dest.relative_to(repo))

    dest.write_text(markdown, encoding="utf-8")

    copied_rels: list[str] = []
    for src, rel_att in planned_attachments:
        att_dest = repo / rel_att
        att_dest.parent.mkdir(parents=True, exist_ok=True)
        idx = 1
        while att_dest.exists():
            att_dest = att_dest.with_name(f"{Path(rel_att).stem}_{idx}{Path(rel_att).suffix}")
            idx += 1
        shutil.copy2(src, att_dest)
        copied_rels.append(str(att_dest.relative_to(repo)))

    rc_add, out_add, err_add = _run_git(repo, ["add", rel_path, *copied_rels], timeout=10)
    if rc_add != 0:
        return {"ok": False, "error": err_add or out_add}

    commit_msg = f"[{sender}] 요청: {slugify_title(title, max_len=32)} (to-{target_inbox_id})"
    rc_cmt, out_cmt, err_cmt = _run_git(repo, ["commit", "-m", commit_msg], timeout=10)
    if rc_cmt != 0:
        return {"ok": False, "error": err_cmt or out_cmt}

    _, sha, _ = _run_git(repo, ["rev-parse", "HEAD"], timeout=5)
    rc_rem, rem_out, _ = _run_git(repo, ["remote"], timeout=5)
    pushed = False
    if rc_rem == 0 and rem_out:
        rc_push, out_push, err_push = _run_git(repo, ["push"], timeout=25)
        if rc_push != 0:
            return {
                "ok": False,
                "committed": True,
                "sha": sha,
                "rel_path": rel_path,
                "copied_attachments": copied_rels,
                "error": f"git push failed: {err_push or out_push}",
            }
        pushed = True

    return {
        "ok": True,
        "dry_run": False,
        "committed": True,
        "pushed": pushed,
        "sha": sha,
        "rel_path": rel_path,
        "filename": dest.name,
        "markdown": markdown,
        "copied_attachments": copied_rels,
    }


def _parse_inbox_file(path: Path, repo: Path, inbox_owner: str) -> dict[str, Any]:
    rel_path = str(path.relative_to(repo))
    m = FILENAME_RE.match(path.name)
    text = path.read_text(encoding="utf-8", errors="replace")
    fm: dict[str, str] = {}
    body_lines: list[str] = []
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            for line in parts[1].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    fm[k.strip()] = v.strip()
            body_lines = [ln.strip() for ln in parts[2].splitlines() if ln.strip()]
    if not body_lines:
        body_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    preview = " / ".join(body_lines[:2])[:180]
    body = "\n".join(body_lines)
    state = fm.get("state") or (m.group("state") if m else "open")
    ts = m.group("ts") if m else ""
    req_type = fm.get("type") or (m.group("type") if m else "req")
    sender = fm.get("from") or (m.group("from") if m else "")
    target = fm.get("to") or (m.group("to") if m else inbox_owner)
    title = m.group("title") if m else path.stem

    # file_key strips the mutable _open/_wip/_hold/_done segment so transitions map consistently
    file_key = f"{ts}_{req_type}_{sender}-to-{target}_{title}" if m else path.name
    return {
        "file_key": file_key,
        "filename": path.name,
        "rel_path": rel_path,
        "inbox_owner": inbox_owner,
        "type": req_type,
        "from": sender,
        "to": target,
        "state": state,
        "title": title,
        "timestamp": ts,
        "model": fm.get("model", ""),
        "preview": preview,
        "body": body,
    }


def scan_inbox(repo_path: str | Path, archive_limit: int = 25) -> dict[str, Any]:
    """Scan inbox/to-*/ and recent inbox/archive/*/ items."""
    repo = Path(repo_path)
    inbox_dir = repo / "inbox"
    items: list[dict[str, Any]] = []
    if not inbox_dir.exists():
        return {"items": [], "counts": {"open": 0, "wip": 0, "hold": 0, "done": 0}}

    for folder in sorted(inbox_dir.glob("to-*")):
        if not folder.is_dir():
            continue
        owner = folder.name[3:]
        for md_file in sorted(folder.glob("*.md"), reverse=True):
            if md_file.name.lower() == "readme.md":
                continue
            items.append(_parse_inbox_file(md_file, repo, owner))

    archive_files: list[Path] = []
    archive_dir = inbox_dir / "archive"
    if archive_dir.exists():
        archive_files = sorted(archive_dir.glob("**/*.md"), key=lambda p: p.name, reverse=True)[:archive_limit]
    for md_file in archive_files:
        items.append(_parse_inbox_file(md_file, repo, "archive"))

    counts = {"open": 0, "wip": 0, "hold": 0, "done": 0}
    for it in items:
        st = it["state"]
        counts[st] = counts.get(st, 0) + 1
    return {"items": items, "counts": counts}


def read_repo_file(repo_path: str | Path, rel_path: str) -> dict[str, Any]:
    """Safely read a file inside shared Git repository, preventing path traversal."""
    repo = Path(repo_path).resolve()
    target = (repo / rel_path).resolve()
    try:
        target.relative_to(repo)
    except ValueError:
        return {"ok": False, "error": "Invalid path outside repository"}
    if not target.is_file():
        return {"ok": False, "error": "File not found"}
    return {
        "ok": True,
        "rel_path": str(target.relative_to(repo)),
        "content": target.read_text(encoding="utf-8", errors="replace"),
    }


def get_recent_commits(repo_path: str | Path, limit: int = 20) -> list[dict[str, str]]:
    rc, out, _ = _run_git(
        repo_path,
        ["log", f"-n{limit}", "--pretty=format:%h\t%ci\t%s"],
        timeout=10,
    )
    if rc != 0 or not out:
        return []
    commits: list[dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            commits.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
    return commits


async def async_sync_repo(repo_path: str | Path) -> dict[str, Any]:
    return await asyncio.to_thread(sync_repo, repo_path)


async def async_get_remote_head_sha(repo_path: str | Path) -> dict[str, Any]:
    return await asyncio.to_thread(get_remote_head_sha, repo_path)


async def async_create_and_push_request(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return await asyncio.to_thread(create_and_push_request, *args, **kwargs)
