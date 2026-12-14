"""Safe local file browsing, previewing, raw serving, and upload handling for Agent Command Center."""

from __future__ import annotations

import datetime as dt
import mimetypes
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

KST = dt.timezone(dt.timedelta(hours=9))

def get_default_allowed_roots() -> dict[str, Path]:
    """Build safe default browsable file roots from env vars and user home."""
    workspace = Path(os.environ.get("ACC_WORKSPACE_DIR") or Path.home()).expanduser()
    obsidian = Path(os.environ.get("OBSIDIAN_VAULT_DIR") or (Path.home() / "Obsidian" / "my-vault")).expanduser()
    tmp_root = Path(tempfile.gettempdir()) if os.name == "nt" else Path("/tmp")
    return {
        "uploads": Path(__file__).resolve().parent.parent / "data" / "uploads",
        "workspace": workspace,
        "obsidian": obsidian,
        "tmp": tmp_root,
        "agy_brain": Path.home() / ".gemini" / "antigravity-cli" / "brain",
    }


DEFAULT_ALLOWED_ROOTS: dict[str, Path] = get_default_allowed_roots()

ROOT_LABELS: dict[str, str] = {
    "uploads": "업로드함",
    "workspace": "작업 폴더",
    "obsidian": "옵시디언 볼트",
    "tmp": "임시(/tmp)",
    "agy_brain": "AGY 아티팩트",
}

BLOCKED_NAMES = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".env",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "pickle_sessions",
    "muse_cookies",
    "hub.db",
    "hub.db-wal",
    "hub.db-shm",
    "agents.json",
}

BLOCKED_EXTS = {".pem", ".key", ".p12", ".pfx"}

SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".DS_Store",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp", ".ico", ".avif"}
PDF_EXTS = {".pdf"}
MEDIA_EXTS = {".mp4", ".webm", ".mov", ".m4a", ".mp3", ".wav", ".ogg"}
MARKDOWN_EXTS = {".md", ".markdown", ".mdx"}
TEXT_EXTS = {
    ".txt",
    ".log",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".csv",
    ".tsv",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".scss",
    ".html",
    ".htm",
    ".xml",
    ".sh",
    ".zsh",
    ".bash",
    ".sql",
    ".rs",
    ".go",
    ".java",
    ".rb",
    ".c",
    ".cpp",
    ".h",
}

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # Legacy constant kept for compatibility
MIN_FREE_BYTES_AFTER_UPLOAD = 5 * 1024 * 1024 * 1024  # 5 GiB safety floor
MAX_TEXT_PREVIEW_BYTES = 300 * 1024  # 300 KB


def classify_file(path: Path) -> tuple[str, str]:
    """Return `(kind, mime)` for a file path."""
    ext = path.suffix.lower()
    mime, _ = mimetypes.guess_type(str(path))
    if ext == ".apk":
        return "binary", "application/vnd.android.package-archive"
    if ext in {".aab", ".zip"}:
        return "binary", "application/zip"
    if ext in MARKDOWN_EXTS:
        return "markdown", mime or "text/markdown; charset=utf-8"
    if ext in IMAGE_EXTS:
        if ext == ".svg":
            return "image", "image/svg+xml"
        if ext == ".webp":
            return "image", "image/webp"
        return "image", mime or "image/png"
    if ext in PDF_EXTS:
        return "pdf", mime or "application/pdf"
    if ext in MEDIA_EXTS:
        return "media", mime or "application/octet-stream"
    if ext in TEXT_EXTS or (mime and mime.startswith("text/")):
        return "text", mime or "text/plain; charset=utf-8"
    return "binary", mime or "application/octet-stream"


def build_content_disposition(filename: str, *, attachment: bool = False) -> str:
    """Build an RFC 5987 safe `Content-Disposition` header preserving UTF-8 filenames."""
    disp = "attachment" if attachment else "inline"
    clean_name = Path(filename or "download").name or "download"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", clean_name) or "download"
    encoded = quote(clean_name, safe="")
    return f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'


def normalize_requested_path(raw_path: str) -> str:
    """Normalize `file:///...#L1-L2` or URL-encoded path strings into a local filesystem path."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
        if cleaned.startswith("localhost/"):
            cleaned = "/" + cleaned[len("localhost/") :]
    cleaned = cleaned.split("#", 1)[0]
    cleaned = unquote(cleaned)
    return cleaned


def _resolved_roots(roots: dict[str, Path] | None = None) -> dict[str, Path]:
    src = DEFAULT_ALLOWED_ROOTS if roots is None else roots
    return {k: Path(v).expanduser().resolve() for k, v in src.items()}


def _is_blocked_path(resolved: Path) -> bool:
    for part in resolved.parts:
        low = part.lower()
        if low in BLOCKED_NAMES or low.startswith(".env."):
            return True
    if resolved.suffix.lower() in BLOCKED_EXTS:
        return True
    return False


def resolve_safe_path(
    raw_path: str,
    *,
    roots: dict[str, Path] | None = None,
    must_exist: bool = True,
) -> Path:
    """Resolve and validate that `raw_path` resides within `roots` and is not sensitive."""
    normalized = normalize_requested_path(raw_path)
    if not normalized:
        raise ValueError("파일 경로가 비어 있습니다.")

    target = Path(normalized).expanduser()
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ValueError(f"유효하지 않은 경로입니다: {exc}") from exc

    if _is_blocked_path(resolved):
        raise PermissionError("보안상 접근이 제한된 파일입니다.")

    allowed = _resolved_roots(roots)
    if not any(resolved == root or root in resolved.parents for root in allowed.values()):
        raise PermissionError("허용된 경로 밖의 파일에는 접근할 수 없습니다.")

    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"파일 또는 폴더를 찾을 수 없습니다: {resolved.name}")

    return resolved


def list_roots(roots: dict[str, Path] | None = None) -> list[dict[str, Any]]:
    """Return configured allowed root directories (ensuring `uploads` exists)."""
    src = roots or DEFAULT_ALLOWED_ROOTS
    out: list[dict[str, Any]] = []
    for key, p in src.items():
        path_obj = Path(p).expanduser()
        if key == "uploads":
            path_obj.mkdir(parents=True, exist_ok=True)
        resolved = path_obj.resolve()
        out.append(
            {
                "key": key,
                "label": ROOT_LABELS.get(key, key),
                "path": str(resolved),
                "exists": resolved.exists(),
            }
        )
    return out


def _make_raw_url(path: Path) -> str:
    return f"/api/files/raw?path={quote(str(path), safe='')}"


def list_directory(
    raw_path: str,
    *,
    roots: dict[str, Path] | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """List directory contents inside allowed roots (dirs first alpha, files newest first)."""
    resolved = resolve_safe_path(raw_path, roots=roots, must_exist=True)
    if not resolved.is_dir():
        raise ValueError("폴더 경로가 아닙니다.")

    allowed = _resolved_roots(roots)
    parent = ""
    if resolved.parent != resolved:
        p_res = resolved.parent
        if any(p_res == r or r in p_res.parents for r in allowed.values()):
            parent = str(p_res)

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    try:
        with os.scandir(resolved) as it:
            for entry in it:
                name = entry.name
                low = name.lower()
                if name in SKIP_DIR_NAMES or low in BLOCKED_NAMES or low.startswith(".env."):
                    continue
                if name.startswith("."):
                    continue
                try:
                    entry_path = Path(entry.path).resolve()
                    if _is_blocked_path(entry_path):
                        continue
                    if not any(entry_path == r or r in entry_path.parents for r in allowed.values()):
                        continue
                    st = entry.stat()
                    is_dir = entry.is_dir()
                except OSError:
                    continue

                if is_dir:
                    dirs.append(
                        {
                            "name": name,
                            "path": str(entry_path),
                            "is_dir": True,
                            "size": 0,
                            "mtime": st.st_mtime,
                            "kind": "dir",
                            "ext": "",
                            "raw_url": "",
                        }
                    )
                else:
                    kind, _mime = classify_file(entry_path)
                    files.append(
                        {
                            "name": name,
                            "path": str(entry_path),
                            "is_dir": False,
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                            "kind": kind,
                            "ext": entry_path.suffix.lower(),
                            "raw_url": _make_raw_url(entry_path),
                        }
                    )
    except PermissionError as exc:
        raise PermissionError("폴더를 읽을 권한이 없습니다.") from exc

    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: (-float(x["mtime"]), x["name"].lower()))
    items = (dirs + files)[: max(1, limit)]

    return {
        "ok": True,
        "path": str(resolved),
        "parent": parent,
        "items": items,
    }


def _looks_binary(sample: bytes) -> bool:
    return b"\x00" in sample


def read_file_preview(
    raw_path: str,
    *,
    roots: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Read preview metadata and safe UTF-8 text (when applicable) for a file inside allowed roots."""
    resolved = resolve_safe_path(raw_path, roots=roots, must_exist=True)
    if not resolved.is_file():
        raise ValueError("일반 파일이 아닙니다.")

    st = resolved.stat()
    kind, mime = classify_file(resolved)
    raw_url = _make_raw_url(resolved)
    content = ""
    truncated = False
    force_binary_exts = {".apk", ".aab", ".zip", ".dmg", ".pkg", ".ipa", ".7z", ".gz", ".tgz"}

    if kind in {"markdown", "text"} or (
        kind == "binary" and resolved.suffix.lower() not in force_binary_exts and st.st_size <= 512 * 1024
    ):
        with resolved.open("rb") as fh:
            raw_bytes = fh.read(MAX_TEXT_PREVIEW_BYTES + 1)
        if len(raw_bytes) > MAX_TEXT_PREVIEW_BYTES:
            truncated = True
            raw_bytes = raw_bytes[:MAX_TEXT_PREVIEW_BYTES]
        if kind in {"markdown", "text"} or not _looks_binary(raw_bytes[:4096]):
            if kind == "binary":
                kind = "text"
            content = raw_bytes.decode("utf-8", errors="replace")

    return {
        "ok": True,
        "path": str(resolved),
        "name": resolved.name,
        "ext": resolved.suffix.lower(),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "kind": kind,
        "mime": mime,
        "raw_url": raw_url,
        "download_url": f"{raw_url}&download=1",
        "content": content,
        "truncated": truncated,
    }


def _sanitize_filename(filename: str) -> str:
    base = Path(str(filename or "").replace("\\", "/")).name.strip()
    if not base:
        return "upload.bin"
    cleaned = re.sub(r"[^0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ._-]+", "_", base).strip("._")
    if not cleaned:
        return "upload.bin"
    if len(cleaned) > 100:
        stem = Path(cleaned).stem[:80]
        ext = Path(cleaned).suffix[:20]
        cleaned = f"{stem}{ext}"
    return cleaned


def has_upload_headroom(directory: Path, incoming_bytes: int = 0) -> bool:
    """Return True if at least MIN_FREE_BYTES_AFTER_UPLOAD remains free after upload."""
    target = directory.expanduser()
    while not target.exists() and target != target.parent:
        target = target.parent
    return shutil.disk_usage(target).free - max(incoming_bytes, 0) >= MIN_FREE_BYTES_AFTER_UPLOAD


def open_upload_target(
    filename: str,
    *,
    uploads_dir: Path | None = None,
    now: dt.datetime | None = None,
):
    """Exclusively open `uploads/YYYY-MM-DD/HHMMSS_<name>` and return `(path, writable_file)`."""
    ts_now = now or dt.datetime.now(KST)
    day_dir = (uploads_dir or DEFAULT_ALLOWED_ROOTS["uploads"]).expanduser() / ts_now.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)

    safe_name = _sanitize_filename(filename)
    prefix = ts_now.strftime("%H%M%S")
    stem, ext = Path(safe_name).stem, Path(safe_name).suffix
    idx = 0
    while True:
        candidate = day_dir / (f"{prefix}_{safe_name}" if idx == 0 else f"{prefix}_{stem}_{idx}{ext}")
        try:
            return candidate, open(candidate, "xb")
        except FileExistsError:
            idx += 1


def describe_uploaded_file(path: Path) -> dict[str, Any]:
    """Return upload response metadata for a written file."""
    resolved = path.resolve()
    st = resolved.stat()
    kind, mime = classify_file(resolved)
    return {
        "ok": True,
        "path": str(resolved),
        "name": resolved.name,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "kind": kind,
        "mime": mime,
        "raw_url": _make_raw_url(resolved),
    }


def save_uploaded_file(
    filename: str,
    data: bytes,
    *,
    uploads_dir: Path | None = None,
    max_bytes: int | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Save raw uploaded bytes safely into `uploads/YYYY-MM-DD/HHMMSS_<name>` (max_bytes=None means unlimited)."""
    if not data:
        raise ValueError("빈 파일은 업로드할 수 없습니다.")
    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError(f"파일 크기가 최대 한도({max_bytes // (1024 * 1024)}MB)를 초과했습니다.")

    path, fh = open_upload_target(filename, uploads_dir=uploads_dir, now=now)
    with fh:
        fh.write(data)
    return describe_uploaded_file(path)
