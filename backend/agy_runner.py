"""Local Antigravity (`agy`) CLI runner and full Herdr (`agy` + `OmO`) pane bridge."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlparse

def _default_herdr_socket() -> str:
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return str(appdata / "herdr" / "herdr.sock")
    return str(Path.home() / ".config" / "herdr" / "herdr.sock")


HERDR_BIN = os.environ.get("HERDR_BIN") or shutil.which("herdr") or ("herdr" if os.name == "nt" else "/usr/local/bin/herdr")
HERDR_SOCKET = os.environ.get("HERDR_SOCKET_PATH") or _default_herdr_socket()
BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
ACCOUNTS_DIR = Path.home() / ".gemini" / "accounts"
ALLOWED_HERDR_KEYS = {
    "Enter",
    "Escape",
    "Tab",
    "Shift+Tab",
    "Up",
    "Down",
    "Left",
    "Right",
    "Space",
    "Backspace",
    "y",
    "n",
    "Ctrl+c",
}
EFFORT_LEVEL_CHOICES = ("minimal", "low", "medium", "high", "xhigh", "max", "off")
AGY_EFFORT_LEVEL_CHOICES = ("low", "medium", "high", "xhigh")
ALLOWED_SLASH_COMMANDS = {"/usage", "/model", "/new", "/clear", "/compact", "/efforts", "/effort"}
ALLOWED_SLASH_COMMANDS_BY_AGENT: dict[str, set[str]] = {
    "agy": {"/usage", "/model", "/new", "/clear", "/compact", "/effort"},
    "pi": {"/model", "/new", "/compact", "/efforts"},
}


def extract_pane_effort(model_str: str) -> str:
    """Extract normalized effort token (`low|medium|high|xhigh|minimal|max|off`) from a pane model string."""
    txt = str(model_str or "").strip().lower()
    if not txt:
        return ""
    m = re.search(r"\b(minimal|xhigh|medium|high|low|max|off)\b", txt)
    return m.group(1) if m else ""


def parse_slash_command(raw: str | None) -> tuple[str, str]:
    """Parse `(base_command, arg)` from raw slash input; returns `("", "")` for ordinary text."""
    text = str(raw or "").strip()
    if not text.startswith("/"):
        return "", ""
    parts = text.split()
    base = parts[0].lower()
    if base == "/efforts":
        arg = " ".join(parts[1:]).strip().lower()
        return base, arg
    if len(parts) == 1 and base in ALLOWED_SLASH_COMMANDS:
        return base, ""
    return "", ""


def get_allowed_slash_commands(agent_kind: str | None) -> set[str]:
    """Return supported slash commands for a Herdr pane's agent kind."""
    return set(ALLOWED_SLASH_COMMANDS_BY_AGENT.get(str(agent_kind or "").strip(), ()))


def slash_unsupported_error(agent_kind: str | None, command: str = "") -> str:
    """Return a clear user-facing error when a pane/command pair is unsupported."""
    kind = str(agent_kind or "").strip()
    if kind == "pi":
        return "OmO 터미널에서는 /model, /efforts, /compact, /new 명령만 지원됩니다."
    if kind not in ALLOWED_SLASH_COMMANDS_BY_AGENT:
        return "슬래시 명령은 agy 또는 OmO 터미널에서만 지원됩니다."
    base, _ = parse_slash_command(command)
    if kind == "agy" and base == "/efforts":
        return "/efforts 명령은 OmO 터미널에서만 지원됩니다."
    return f"지원하지 않는 슬래시 명령입니다: {command or '(없음)'}"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PANE_LOCKS: dict[str, asyncio.Lock] = {}
_MANUAL_INTERRUPT_TS: dict[str, float] = {}
_SESSION_KIND_CACHE: dict[tuple[str, str], bool] = {}
_PANE_MAIN_SESSION_CACHE: dict[str, str] = {}
_PANE_RESET_SESSION: dict[str, str] = {}
_PANE_COMPACT_BASELINE: dict[str, tuple[str, int, int, int]] = {}
_PANE_FRESH_AGY_CACHE: dict[str, tuple[float, bool]] = {}
_TRANSCRIPT_USAGE_CACHE: dict[tuple[str, str], tuple[float, int, int, dict[str, Any]]] = {}

TRANSCRIPT_WARN_TURNS = max(1, int(os.getenv("ACC_TRANSCRIPT_WARN_TURNS", "12") or 12))
TRANSCRIPT_WARN_STEPS = max(1, int(os.getenv("ACC_TRANSCRIPT_WARN_STEPS", "120") or 120))
TRANSCRIPT_WARN_KB = max(1.0, float(os.getenv("ACC_TRANSCRIPT_WARN_KB", "400") or 400))
TRANSCRIPT_CRIT_TURNS = max(TRANSCRIPT_WARN_TURNS, int(os.getenv("ACC_TRANSCRIPT_CRIT_TURNS", "20") or 20))
TRANSCRIPT_CRIT_STEPS = max(TRANSCRIPT_WARN_STEPS, int(os.getenv("ACC_TRANSCRIPT_CRIT_STEPS", "220") or 220))
TRANSCRIPT_CRIT_KB = max(TRANSCRIPT_WARN_KB, float(os.getenv("ACC_TRANSCRIPT_CRIT_KB", "800") or 800))


def get_transcript_usage(
    session_id: str,
    *,
    brain_dir: Path | None = None,
    baseline: tuple[int, int, int] | None = None,
) -> dict[str, Any] | None:
    """Return cached conversation volume metrics and threshold level for a local `agy` transcript."""
    if not session_id:
        return None
    base = brain_dir or BRAIN_DIR
    logs_dir = base / session_id / ".system_generated" / "logs"
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    try:
        if not compact_path.exists():
            return None
        c_stat = compact_path.stat()
        mtime = float(c_stat.st_mtime)
        compact_bytes = int(c_stat.st_size)
        full_bytes = int(full_path.stat().st_size) if full_path.exists() else compact_bytes
    except OSError:
        return None

    cache_key = (str(base), session_id)
    cached = _TRANSCRIPT_USAGE_CACHE.get(cache_key)
    if cached and cached[0] == mtime and cached[1] == compact_bytes and cached[2] == full_bytes:
        raw_metrics = dict(cached[3])
    else:
        steps = 0
        user_turns = 0
        post_compact_bytes = 0
        compacted = False
        try:
            with compact_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    line_bytes = len(line.encode("utf-8", errors="replace"))
                    if "CHECKPOINT" in line and "compaction" in line:
                        try:
                            obj = json.loads(line)
                            if (
                                isinstance(obj, dict)
                                and obj.get("type") == "CHECKPOINT"
                                and isinstance(obj.get("content"), str)
                                and "# Resuming from a compaction" in obj["content"]
                            ):
                                user_turns = 0
                                steps = 0
                                post_compact_bytes = 0
                                compacted = True
                                continue
                        except json.JSONDecodeError:
                            pass
                    steps += 1
                    post_compact_bytes += line_bytes
                    if "USER_INPUT" in line:
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict) and obj.get("type") == "USER_INPUT":
                                user_turns += 1
                        except json.JSONDecodeError:
                            pass
        except OSError:
            return None
        eff_full_bytes = (
            int(full_bytes * (post_compact_bytes / max(1, compact_bytes)))
            if compacted
            else full_bytes
        )
        raw_metrics = {
            "user_turns": user_turns,
            "steps": steps,
            "full_bytes": eff_full_bytes,
            "compacted": compacted,
        }
        _TRANSCRIPT_USAGE_CACHE[cache_key] = (mtime, compact_bytes, full_bytes, raw_metrics)

    base_turns, base_steps, base_bytes = (0, 0, 0) if raw_metrics.get("compacted") else (baseline or (0, 0, 0))
    user_turns = max(0, int(raw_metrics["user_turns"]) - base_turns)
    steps = max(0, int(raw_metrics["steps"]) - base_steps)
    eff_bytes = max(0, int(raw_metrics["full_bytes"]) - base_bytes)
    full_kb = round(eff_bytes / 1024.0, 1)
    if user_turns >= TRANSCRIPT_CRIT_TURNS or steps >= TRANSCRIPT_CRIT_STEPS or full_kb >= TRANSCRIPT_CRIT_KB:
        level = "critical"
        recommended_action = "new"
    elif user_turns >= TRANSCRIPT_WARN_TURNS or steps >= TRANSCRIPT_WARN_STEPS or full_kb >= TRANSCRIPT_WARN_KB:
        level = "warn"
        recommended_action = "compact"
    else:
        level = "ok"
        recommended_action = ""

    ratio = max(
        user_turns / TRANSCRIPT_CRIT_TURNS,
        steps / TRANSCRIPT_CRIT_STEPS,
        full_kb / TRANSCRIPT_CRIT_KB,
    )
    return {
        "user_turns": user_turns,
        "steps": steps,
        "full_kb": full_kb,
        "pct": min(100, int(round(ratio * 100))),
        "level": level,
        "recommended_action": recommended_action,
        "thresholds": {
            "warn_turns": TRANSCRIPT_WARN_TURNS,
            "warn_steps": TRANSCRIPT_WARN_STEPS,
            "warn_kb": TRANSCRIPT_WARN_KB,
            "crit_turns": TRANSCRIPT_CRIT_TURNS,
            "crit_steps": TRANSCRIPT_CRIT_STEPS,
            "crit_kb": TRANSCRIPT_CRIT_KB,
        },
    }


_AGY_FRESH_PLACEHOLDER_PREFIXES = (
    "auto mode:",
    "type a message",
    "type your message",
    "ask anything",
    "enter a prompt",
)


def _is_fresh_agy_screen(text: str) -> bool:
    """Return True when terminal text shows the fresh Antigravity CLI welcome banner with no turns yet."""
    clean = ANSI_RE.sub("", text or "")
    if not clean or "Antigravity CLI" not in clean:
        return False
    lines = clean.splitlines()
    banner_idx = -1
    for i, line in enumerate(lines):
        if "Antigravity CLI" in line:
            banner_idx = i
    if banner_idx < 0:
        return False
    for line in lines[banner_idx + 1 :]:
        s = line.strip()
        if not s:
            continue
        if s.startswith(("● ", "○ ", "✓ ", "✗ ")):
            return False
        if s.startswith(">"):
            rest = s[1:].strip()
            if rest and not rest.lower().startswith(_AGY_FRESH_PLACEHOLDER_PREFIXES):
                return False
    return True


def _is_herdr_pane_fresh_agy(pane_id: str, *, ttl_sec: float = 4.0) -> bool:
    """Check (with short TTL cache) whether a local idle `agy` pane is on a fresh welcome screen."""
    if not pane_id or "@" in pane_id:
        return False
    now = time.monotonic()
    cached = _PANE_FRESH_AGY_CACHE.get(pane_id)
    if cached and (now - cached[0]) < ttl_sec:
        return cached[1]
    res = read_herdr_pane(pane_id, max_lines=35)
    is_fresh = bool(res.get("ok") and _is_fresh_agy_screen(str(res.get("text") or "")))
    _PANE_FRESH_AGY_CACHE[pane_id] = (now, is_fresh)
    return is_fresh


def mark_pane_new_conversation(pane_id: str, old_session_id: str = "") -> None:
    """Clear cached session/threshold state when `/new` or `/clear` is run on a pane."""
    if not pane_id:
        return
    prev = old_session_id or _PANE_MAIN_SESSION_CACHE.pop(pane_id, "")
    _PANE_MAIN_SESSION_CACHE.pop(pane_id, None)
    _PANE_COMPACT_BASELINE.pop(pane_id, None)
    _PANE_FRESH_AGY_CACHE[pane_id] = (time.monotonic(), True)
    if prev:
        _PANE_RESET_SESSION[pane_id] = prev


def mark_pane_compacted(pane_id: str, session_id: str, *, brain_dir: Path | None = None) -> None:
    """Record current transcript volume as baseline after `/compact` completes."""
    if not pane_id or not session_id:
        return
    usage = get_transcript_usage(session_id, brain_dir=brain_dir)
    if not usage:
        return
    base = brain_dir or BRAIN_DIR
    full_path = base / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    compact_path = base / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        full_bytes = int(full_path.stat().st_size) if full_path.exists() else int(compact_path.stat().st_size)
    except OSError:
        full_bytes = int(round(float(usage.get("full_kb", 0.0)) * 1024))
    _PANE_COMPACT_BASELINE[pane_id] = (
        session_id,
        int(usage.get("user_turns", 0)),
        int(usage.get("steps", 0)),
        full_bytes,
    )


def is_subagent_transcript(session_id: str, *, brain_dir: Path | None = None) -> bool:
    """Return True when `transcript.jsonl` belongs to an internal subagent (SYSTEM_MESSAGE only, no USER_INPUT)."""
    if not session_id:
        return False
    base = brain_dir or BRAIN_DIR
    cache_key = (str(base), session_id)
    if cache_key in _SESSION_KIND_CACHE:
        return _SESSION_KIND_CACHE[cache_key]

    tp = base / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.exists():
        return False

    saw_system_head = False
    try:
        with tp.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") == "USER_INPUT":
                    _SESSION_KIND_CACHE[cache_key] = False
                    return False
                if obj.get("source") == "SYSTEM" and obj.get("type") == "SYSTEM_MESSAGE":
                    saw_system_head = True
    except OSError:
        return False

    if saw_system_head:
        _SESSION_KIND_CACHE[cache_key] = True
        return True
    _SESSION_KIND_CACHE[cache_key] = False
    return False

SSH_CONTROL_PATH = "/tmp/hub-ssh-%r@%h:%p"
REMOTE_CACHE_TTL_SEC = 3.0
REMOTE_ACCOUNT_CACHE_TTL_SEC = 30.0
PANE_MODEL_CACHE_TTL_SEC = 20.0
PANE_MODEL_MIN_INTERVAL_SEC = 4.0
_REMOTE_MACHINES_CACHE: tuple[float, list[str]] = (0.0, [])
_REMOTE_PANES_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_REMOTE_SESSION_CACHE: dict[str, tuple[float, tuple[str, float]]] = {}
_REMOTE_ACCOUNT_CACHE: dict[str, tuple[float, str]] = {}
_PANE_MODEL_CACHE: dict[str, tuple[float, int, str]] = {}

_EFFORT_TOKENS = {"low", "medium", "high", "xhigh", "max", "minimal", "off"}
_AGY_NON_MODEL_TOKENS = {
    "accept-edits",
    "auto",
    "plan",
    "plan mode",
    "default",
    "bypass",
    "bypass permissions",
    "bypass-permissions",
    "orchestrator",
    "yolo",
    "manual",
    "ask",
    "edit",
    "normal",
}
_AGY_KEY_HINT_PHRASES = (
    "for shortcuts",
    "to cancel",
    "to select",
    "to navigate",
    "to dismiss",
    "shift+tab",
    "ctrl+",
    "esc ",
)
_MODEL_HINT_RE = re.compile(
    r"\b(gemini|claude|gpt|o1|o3|o4|deepseek|qwen|llama|mistral|grok|agnes|sonnet|opus|haiku|flash|pro|neon|argon|hydrogen|codex|krypton|xenon)\b",
    re.IGNORECASE,
)
_PI_MODEL_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._/-]{2,})(?::(?P<effort>low|medium|high|xhigh|max|minimal|off|auto))?$",
    re.IGNORECASE,
)


def extract_pane_model_from_screen(screen_text: str, agent_kind: str = "agy") -> str:
    """Parse running model name (and effort level if shown) from Herdr TUI footer."""
    if agent_kind not in {"agy", "pi"} or not screen_text:
        return ""
    clean = ANSI_RE.sub("", screen_text)
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    saw_orchestrator = False
    for line in reversed(lines[-6:]):
        if agent_kind == "agy":
            if "·" not in line:
                continue
            right = re.split(r"\s{2,}", line)[-1]
            parts = [p.strip() for p in right.split("·") if p.strip()]
            if any(p.lower() == "orchestrator" for p in parts):
                saw_orchestrator = True
            filtered = [
                p
                for p in parts
                if p.lower() not in _AGY_NON_MODEL_TOKENS
                and not any(phrase in p.lower() for phrase in _AGY_KEY_HINT_PHRASES)
            ]
            if not filtered:
                continue
            head = filtered[0]
            if not re.search(r"[A-Za-z]", head):
                continue
            has_effort = len(filtered) >= 2 and filtered[1].lower() in _EFFORT_TOKENS
            if _MODEL_HINT_RE.search(head) or has_effort:
                if has_effort:
                    return f"{head} · {filtered[1].lower()}"
                return head
        elif agent_kind == "pi":
            if not ("•" in line or "%" in line or "(auto)" in line):
                continue
            chunks = re.split(r"\s{2,}", line)
            cand = chunks[-1].strip() if len(chunks) > 1 else line.rsplit(None, 1)[-1].strip()
            m = _PI_MODEL_RE.match(cand)
            if not m:
                continue
            name = m.group("name")
            if name.lower().startswith(("http", "/", "…", "(")) or not re.search(r"[A-Za-z]", name):
                continue
            effort = (m.group("effort") or "").lower()
            return f"{name} · {effort}" if effort else name
    if agent_kind == "agy" and saw_orchestrator:
        return "Orchestrator"
    return ""


_UPPER_MODEL_TOKENS = {"gpt", "o1", "o3", "o4"}


def format_agy_model_id(raw_model: str) -> str:
    """Convert raw slug like `gemini-4-hydrogen-xhigh` to `Gemini 4 Hydrogen · xhigh`."""
    raw = str(raw_model or "").strip()
    if not raw:
        return ""
    if " " in raw:
        return raw
    tokens = [t for t in raw.split("-") if t]
    if not tokens:
        return ""
    effort = ""
    if len(tokens) >= 2 and tokens[-1].lower() in _EFFORT_TOKENS:
        effort = tokens.pop().lower()
    formatted: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if re.fullmatch(r"\d+(?:\.\d+)*", tok):
            formatted.append(tok)
        elif low in _UPPER_MODEL_TOKENS:
            formatted.append(low.upper())
        else:
            formatted.append(tok[:1].upper() + tok[1:])
    display = " ".join(formatted)
    return f"{display} · {effort}" if effort else display


def detect_model_from_transcript(session_id: str, *, brain_dir: Path | None = None) -> str:
    """Read latest `model` entry from local `transcript.jsonl` tail as fallback for narrow panes."""
    if not session_id or not re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
        return ""
    tp = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.exists():
        return ""
    try:
        size = tp.stat().st_size
        if size > 65536:
            with tp.open("rb") as fh:
                fh.seek(-65536, os.SEEK_END)
                chunk = fh.read().decode("utf-8", "replace")
            raw_lines = chunk.splitlines()[1:]
        else:
            raw_lines = tp.read_text("utf-8", "replace").splitlines()
    except OSError:
        return ""

    for line in reversed(raw_lines[-60:]):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            raw_model = str(obj.get("model") or "").strip()
            if raw_model:
                return format_agy_model_id(raw_model)
    return ""


def invalidate_pane_model_cache(pane_id: str | None = None) -> None:
    """Clear cached pane model name for one pane or all panes."""
    if pane_id is None:
        _PANE_MODEL_CACHE.clear()
    else:
        _PANE_MODEL_CACHE.pop(pane_id, None)


def detect_herdr_pane_model(
    pane_id: str,
    agent_kind: str,
    *,
    revision: int = -1,
    force: bool = False,
    session_id: str = "",
    brain_dir: Path | None = None,
    machine: str = "",
) -> str:
    """Return cached or freshly parsed model name for an active `agy`/`pi` pane."""
    if agent_kind not in {"agy", "pi"} or not pane_id:
        _PANE_MODEL_CACHE.pop(pane_id, None)
        return ""
    now = time.monotonic()
    cached = _PANE_MODEL_CACHE.get(pane_id)
    cached_model = cached[2] if cached else ""
    if not force and cached is not None:
        ts, cached_rev, _ = cached
        if cached_rev == revision and (now - ts) < PANE_MODEL_CACHE_TTL_SEC:
            return cached_model
        if cached_rev != revision and (now - ts) < PANE_MODEL_MIN_INTERVAL_SEC:
            return cached_model

    try:
        scr = read_herdr_pane(pane_id, 10)
    except Exception:
        return cached_model
    if not isinstance(scr, dict) or not scr.get("ok"):
        return cached_model

    parsed = extract_pane_model_from_screen(scr.get("text", ""), agent_kind)
    if parsed:
        resolved = parsed
    else:
        transcript_model = (
            detect_model_from_transcript(session_id, brain_dir=brain_dir)
            if (agent_kind == "agy" and session_id and not machine)
            else ""
        )
        resolved = transcript_model or cached_model
    _PANE_MODEL_CACHE[pane_id] = (now, revision, resolved)
    return resolved


def parse_herdr_pane_id(pane_id: str) -> tuple[str, str]:
    """Split `<machine>@<raw_pane_id>` into `(machine, raw_pane_id)`."""
    raw = str(pane_id or "").strip()
    if "@" in raw:
        machine, pid = raw.split("@", 1)
        if machine and pid:
            return machine, pid
    return "", raw


def _herdr_cmd_args(machine: str, args: list[str]) -> list[str]:
    return ["--machine", machine, *args] if machine else list(args)


def _ssh_base_args(timeout_sec: int = 3) -> list[str]:
    return [
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout_sec}",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={SSH_CONTROL_PATH}",
        "-o",
        "ControlPersist=300",
    ]


def _ssh_run(machine: str, remote_cmd: str, timeout: float = 6.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["ssh", *_ssh_base_args(max(2, int(min(timeout, 5)))), machine, remote_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode or 0, proc.stdout, proc.stderr
    except Exception as exc:
        return 1, "", str(exc)


def upload_file_to_remote_machine(machine: str, local_path: str) -> str:
    """Copy a local file to `/tmp/hub_uploads` on `machine` via multiplexed `scp`."""
    src = Path(local_path)
    if not machine or not src.exists():
        return local_path
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", src.name) or "upload.bin"
    remote_dir = "/tmp/hub_uploads"
    remote_dest = f"{remote_dir}/{int(time.time())}_{safe_name}"
    _ssh_run(machine, f"mkdir -p {shlex.quote(remote_dir)}", timeout=5.0)
    try:
        proc = subprocess.run(
            ["scp", *_ssh_base_args(5), str(src), f"{machine}:{remote_dest}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode == 0:
            return remote_dest
    except Exception:
        pass
    return local_path


def discover_remote_latest_session(machine: str, *, bypass_cache: bool = False) -> tuple[str, float]:
    """Return `(latest_session_id, transcript_mtime)` for an `agy` host over SSH."""
    if not machine:
        return "", 0.0
    now = time.monotonic()
    cached = _REMOTE_SESSION_CACHE.get(machine)
    if not bypass_cache and cached and (now - cached[0]) <= 4.0:
        return cached[1]

    py_code = (
        "import json,pathlib;"
        "files=sorted((pathlib.Path.home()/'.gemini'/'antigravity-cli'/'brain').glob('*/.system_generated/logs/transcript.jsonl'),key=lambda p:p.stat().st_mtime,reverse=True);"
        "\ndef is_main(p):\n"
        "  try:\n"
        "    for ln in p.read_text('utf-8','replace').splitlines()[:10]:\n"
        "      if not ln.strip(): continue\n"
        "      o=json.loads(ln)\n"
        "      if o.get('type')=='USER_INPUT': return True\n"
        "      if o.get('source')=='SYSTEM' and o.get('type')=='SYSTEM_MESSAGE': return False\n"
        "    return False\n"
        "  except Exception:\n"
        "    return False\n"
        "\nif files:\n"
        "  main_files=[p for p in files[:20] if is_main(p)]\n"
        "  latest=main_files[0] if main_files else files[0]\n"
        "  print(f'{latest.parent.parent.parent.name}\\t{latest.stat().st_mtime}')"
    )
    rc, out, _ = _ssh_run(machine, f"python3 -c {shlex.quote(py_code)}", timeout=5.0)
    res = ("", 0.0)
    if rc == 0 and out.strip():
        parts = out.strip().splitlines()[-1].split("\t")
        if len(parts) == 2:
            try:
                res = (parts[0].strip(), float(parts[1]))
            except ValueError:
                pass
    _REMOTE_SESSION_CACHE[machine] = (now, res)
    return res


def discover_remote_agy_account(machine: str, *, bypass_cache: bool = False) -> str:
    """Return active `agy` account email on a remote SSH machine (`id_token_email` or `cli.log` fallback)."""
    if not machine:
        return ""
    now = time.monotonic()
    cached = _REMOTE_ACCOUNT_CACHE.get(machine)
    if not bypass_cache and cached and (now - cached[0]) <= REMOTE_ACCOUNT_CACHE_TTL_SEC:
        return cached[1]

    py_code = (
        "import json,pathlib,re\n"
        "base=pathlib.Path.home()/'.gemini'/'antigravity-cli'\n"
        "tok=base/'antigravity-oauth-token'\n"
        "email=''\n"
        "if tok.exists():\n"
        "  try:\n"
        "    d=json.loads(tok.read_text('utf-8','replace'))\n"
        "    e=str(d.get('id_token_email') or '').strip()\n"
        "    if '@' in e: email=e\n"
        "  except Exception: pass\n"
        "if not email:\n"
        "  log=base/'cli.log'\n"
        "  if log.exists():\n"
        "    try:\n"
        "      txt=log.read_text('utf-8','replace')[-65536:]\n"
        "      ms=re.findall(r'applyAuthResult:\\s*email=([^\\s,]+)', txt)\n"
        "      if ms and '@' in ms[-1]: email=ms[-1]\n"
        "    except Exception: pass\n"
        "if email: print(email.lower())"
    )
    rc, out, _ = _ssh_run(machine, f"python3 -c {shlex.quote(py_code)}", timeout=5.0)
    email = ""
    if rc == 0 and out.strip():
        cand = out.strip().splitlines()[-1].strip().lower()
        if "@" in cand:
            email = cand
    if email:
        _REMOTE_ACCOUNT_CACHE[machine] = (now, email)
        return email
    if not bypass_cache and cached and cached[1] and rc != 0:
        return cached[1]
    _REMOTE_ACCOUNT_CACHE[machine] = (now, "")
    return ""


def _read_remote_transcript_steps(machine: str, session_id: str, *, min_step: int = -1) -> list[dict[str, Any]]:
    if not machine or not session_id:
        return []
    py_code = (
        "import json,pathlib,sys;"
        "sid=sys.argv[1];ms=int(sys.argv[2]);"
        "d=pathlib.Path.home()/'.gemini'/'antigravity-cli'/'brain'/sid/'.system_generated'/'logs';"
        "cp=d/'transcript.jsonl';fp=d/'transcript_full.jsonl';"
        "cl=cp.read_text('utf-8','replace').splitlines() if cp.exists() else [];"
        "fl=None;out=[];"
        "\nfor i,l in enumerate(cl):\n"
        "  if not l.strip(): continue\n"
        "  try: o=json.loads(l)\n"
        "  except Exception: continue\n"
        "  if not isinstance(o,dict): continue\n"
        "  si=int(o.get('step_index',-1))\n"
        "  if ms>=0 and si<=ms: continue\n"
        "  tr=o.get('truncated_fields')\n"
        "  if isinstance(tr,list) and 'content' in tr and fp.exists():\n"
        "    if fl is None: fl=fp.read_text('utf-8','replace').splitlines()\n"
        "    if i<len(fl):\n"
        "      try:\n"
        "        fo=json.loads(fl[i])\n"
        "        if isinstance(fo,dict) and isinstance(fo.get('content'),str): o['content']=fo['content']\n"
        "      except Exception: pass\n"
        "  out.append(o)\n"
        "print(json.dumps(out,ensure_ascii=False))"
    )
    cmd = f"python3 -c {shlex.quote(py_code)} {shlex.quote(session_id)} {int(min_step)}"
    rc, out, _ = _ssh_run(machine, cmd, timeout=8.0)
    if rc != 0 or not out.strip():
        return []
    try:
        parsed = json.loads(out)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _read_remote_transcript_history_raw(
    machine: str,
    session_id: str,
    limit: int,
) -> tuple[list[dict[str, Any]], float]:
    if not machine or not session_id:
        return [], time.time()
    py_code = (
        "import json,pathlib,sys,time;"
        "sid=sys.argv[1];lim=max(1,int(sys.argv[2]));"
        "d=pathlib.Path.home()/'.gemini'/'antigravity-cli'/'brain'/sid/'.system_generated'/'logs';"
        "cp=d/'transcript.jsonl';fp=d/'transcript_full.jsonl';"
        "cl=cp.read_text('utf-8','replace').splitlines() if cp.exists() else [];"
        "mt=cp.stat().st_mtime if cp.exists() else time.time();"
        "cands=[];"
        "\nfor i,l in enumerate(cl):\n"
        "  if not l.strip(): continue\n"
        "  try: o=json.loads(l)\n"
        "  except Exception: continue\n"
        "  if not isinstance(o,dict): continue\n"
        "  st=o.get('type')\n"
        "  if st=='USER_INPUT' or (st=='PLANNER_RESPONSE' and o.get('source')=='MODEL' and (o.get('content') or '').strip()):\n"
        "    cands.append((i,o))\n"
        "sel=cands[-lim:];"
        "need=any(isinstance(o.get('truncated_fields'),list) and 'content' in o['truncated_fields'] for _,o in sel);"
        "fl=fp.read_text('utf-8','replace').splitlines() if (need and fp.exists()) else [];"
        "items=[];"
        "\nfor i,o in sel:\n"
        "  tr=o.get('truncated_fields')\n"
        "  if isinstance(tr,list) and 'content' in tr and i<len(fl):\n"
        "    try:\n"
        "      fo=json.loads(fl[i])\n"
        "      if isinstance(fo,dict) and isinstance(fo.get('content'),str): o['content']=fo['content']\n"
        "    except Exception: pass\n"
        "  items.append(o)\n"
        "print(json.dumps({'mtime':mt,'items':items},ensure_ascii=False))"
    )
    cmd = f"python3 -c {shlex.quote(py_code)} {shlex.quote(session_id)} {int(limit)}"
    rc, out, _ = _ssh_run(machine, cmd, timeout=10.0)
    if rc != 0 or not out.strip():
        return [], time.time()
    try:
        data = json.loads(out)
        return list(data.get("items") or []), float(data.get("mtime") or time.time())
    except (json.JSONDecodeError, TypeError, ValueError):
        return [], time.time()


def _pane_lock(key: str) -> asyncio.Lock:
    if key not in _PANE_LOCKS:
        _PANE_LOCKS[key] = asyncio.Lock()
    return _PANE_LOCKS[key]


def _herdr_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_TAB_ID", "HERDR_WORKSPACE_ID"):
        env.pop(k, None)
    env["HERDR_SOCKET_PATH"] = HERDR_SOCKET
    return env


def parse_agy_stream_line(line: str) -> dict[str, Any]:
    """Parse a single NDJSON line from `agy -p --output-format stream-json`."""
    stripped = line.strip()
    if not stripped:
        return {"conversation_id": "", "delta_text": "", "final_text": "", "error_text": "", "raw_text": ""}

    try:
        ev = json.loads(stripped)
    except json.JSONDecodeError:
        return {
            "conversation_id": "",
            "delta_text": "",
            "final_text": "",
            "error_text": "",
            "raw_text": stripped + "\n",
        }

    if not isinstance(ev, dict):
        return {"conversation_id": "", "delta_text": "", "final_text": "", "error_text": "", "raw_text": ""}

    step_update = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
    result_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}

    conv_id = ""
    for candidate in (
        ev.get("conversation_id"),
        ev.get("conversationId"),
        ev.get("session_id"),
        step_update.get("conversation_id"),
        result_obj.get("conversation_id"),
    ):
        if isinstance(candidate, str) and candidate:
            conv_id = candidate
            break

    event_name = ev.get("event", "")
    ev_type = ev.get("type", "")
    delta_text = ""
    final_text = ""
    error_text = ""

    if event_name == "step_update":
        if step_update.get("step_type") == "agent_response":
            td = step_update.get("text_delta")
            if isinstance(td, str):
                delta_text = td
        if step_update.get("state") == "ERROR" or step_update.get("error"):
            err = step_update.get("error") or step_update.get("message") or "step error"
            error_text = str(err)
    elif event_name == "result":
        resp = result_obj.get("response")
        if isinstance(resp, str):
            final_text = resp
        if result_obj.get("status") not in (None, "SUCCESS", "ok") or result_obj.get("error"):
            err = result_obj.get("error") or result_obj.get("status")
            error_text = str(err)
    elif event_name == "error" or ev.get("error"):
        error_text = str(ev.get("error") or ev.get("message") or "agy stream error")

    if not delta_text and isinstance(ev.get("delta"), dict) and isinstance(ev["delta"].get("text"), str):
        delta_text = ev["delta"]["text"]
    elif not delta_text and isinstance(ev.get("text"), str) and ev_type in {
        "text",
        "assistant_delta",
        "content_block_delta",
        "message",
    }:
        delta_text = ev["text"]
    elif not delta_text and ev_type == "assistant" and isinstance(ev.get("message"), dict):
        blocks = ev["message"].get("content") or []
        parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        if parts:
            delta_text = "".join(parts)

    if not final_text and ev_type == "result" and isinstance(ev.get("result"), str):
        final_text = ev["result"]

    return {
        "conversation_id": conv_id,
        "delta_text": delta_text,
        "final_text": final_text,
        "error_text": error_text,
        "raw_text": "",
    }


def read_transcript_steps(
    session_id: str,
    brain_dir: Path | None = None,
    *,
    min_step: int = -1,
    machine: str = "",
) -> list[dict[str, Any]]:
    """Read Antigravity transcript.jsonl steps (local or remote SSH) and resolve truncated_fields."""
    if not session_id:
        return []
    if machine:
        return _read_remote_transcript_steps(machine, session_id, min_step=min_step)
    logs_dir = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs"
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    if not compact_path.exists():
        return []

    compact_lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
    full_lines: list[str] | None = None

    steps: list[dict[str, Any]] = []
    for idx, line in enumerate(compact_lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        step_idx = int(obj.get("step_index", -1))
        if min_step >= 0 and step_idx <= min_step:
            continue

        trunc = obj.get("truncated_fields")
        if isinstance(trunc, list) and "content" in trunc and full_path.exists():
            if full_lines is None:
                full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if idx < len(full_lines):
                try:
                    full_obj = json.loads(full_lines[idx])
                    if isinstance(full_obj, dict) and isinstance(full_obj.get("content"), str):
                        obj["content"] = full_obj["content"]
                except json.JSONDecodeError:
                    pass
        steps.append(obj)
    return steps


_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_META_BLOCK_RE = re.compile(r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY)>[\s\S]*?</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY)>", re.IGNORECASE)


def extract_user_input_text(raw: str) -> str:
    """Extract clean user prompt text from a `USER_INPUT` transcript step."""
    text = str(raw or "")
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    cleaned = _META_BLOCK_RE.sub("", text)
    return cleaned.strip()


_TOOL_ACTION_MAP: dict[str, str] = {
    "read_file": "파일 읽는 중",
    "edit_file": "코드 수정 중",
    "write_file": "파일 작성 중",
    "run_command": "명령 실행 중",
    "invoke_subagent": "서브에이전트 작업 중",
    "search_web": "웹 검색 중",
    "exit_plan_mode": "실행 전환 중",
    "enter_plan_mode": "계획 검토 중",
    "send_message": "메시지 전달 중",
}


def describe_tool_calls(tool_calls: list[Any]) -> str:
    """Summarize the latest tool call into a short Korean live status label."""
    if not isinstance(tool_calls, list) or not tool_calls:
        return ""
    last = tool_calls[-1]
    if not isinstance(last, dict):
        return ""
    name = str(last.get("name") or "").strip()
    if not name:
        return ""
    base = _TOOL_ACTION_MAP.get(name, f"{name} 실행 중")
    args = last.get("args") if isinstance(last.get("args"), dict) else {}
    raw_summary = args.get("toolSummary")
    if isinstance(raw_summary, str):
        # toolSummary may be JSON-quoted if captured directly
        clean_sum = raw_summary.strip().strip('"').strip()
        if clean_sum:
            return f"{base} · {clean_sum[:36]}"
    return base


def _trim_live_tail(screen_text: str, max_lines: int = 14) -> str:
    """Return the last `max_lines` non-empty, non-chrome terminal lines for live preview."""
    clean = ANSI_RE.sub("", str(screen_text or ""))
    lines = [ln.rstrip() for ln in clean.splitlines()]
    while lines and (_is_tui_chrome_line(lines[-1]) or not lines[-1].strip()):
        lines.pop()
    visible = [ln for ln in lines if ln.strip() and not _is_tui_chrome_line(ln)]
    if len(visible) > max_lines:
        visible = visible[-max_lines:]
    return "\n".join(visible)


def _parse_iso_ts(raw_ts: Any, fallback: float) -> float:
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            iso = raw_ts.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            return dt.datetime.fromisoformat(iso).timestamp()
        except ValueError:
            pass
    return fallback


def read_transcript_history(
    session_id: str,
    pane_id: str,
    display_name: str,
    *,
    limit: int = 30,
    brain_dir: Path | None = None,
    machine: str = "",
) -> list[dict[str, Any]]:
    """Return the latest `limit` chat turns from `transcript.jsonl` (local or remote SSH)."""
    if not session_id:
        return []

    if machine:
        raw_items, fallback_ts = _read_remote_transcript_history_raw(machine, session_id, limit)
        history: list[dict[str, Any]] = []
        for idx, obj in enumerate(raw_items):
            step_index = int(obj.get("step_index", idx))
            raw_content = str(obj.get("content") or "")
            is_user = obj.get("type") == "USER_INPUT"
            text = extract_user_input_text(raw_content) if is_user else raw_content.strip()
            if not text:
                continue
            ts = _parse_iso_ts(obj.get("created_at"), fallback_ts)
            history.append(
                {
                    "id": f"tr-{pane_id}-{step_index}",
                    "channel_id": f"herdr:{pane_id}",
                    "sender": "user" if is_user else display_name,
                    "target_agent": display_name if is_user else "user",
                    "mode": "transcript",
                    "content": text,
                    "status": "done",
                    "created_at": ts,
                    "meta": {
                        "pane_id": pane_id,
                        "conversation_id": session_id,
                        "step_index": step_index,
                        "from_transcript": True,
                    },
                }
            )
        return history

    logs_dir = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs"
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    if not compact_path.exists():
        return []

    compact_lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
    fallback_ts = compact_path.stat().st_mtime
    candidates: list[tuple[int, dict[str, Any]]] = []

    for idx, line in enumerate(compact_lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        stype = obj.get("type")
        if stype == "USER_INPUT":
            candidates.append((idx, obj))
        elif stype == "PLANNER_RESPONSE" and obj.get("source") == "MODEL":
            if (obj.get("content") or "").strip():
                candidates.append((idx, obj))

    if not candidates:
        return []

    selected = candidates[-max(1, limit) :]
    needs_full = any(
        isinstance(obj.get("truncated_fields"), list) and "content" in obj["truncated_fields"]
        for _, obj in selected
    )
    full_lines: list[str] = []
    if needs_full and full_path.exists():
        full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()

    history: list[dict[str, Any]] = []
    for idx, obj in selected:
        trunc = obj.get("truncated_fields")
        if isinstance(trunc, list) and "content" in trunc and idx < len(full_lines):
            try:
                full_obj = json.loads(full_lines[idx])
                if isinstance(full_obj, dict) and isinstance(full_obj.get("content"), str):
                    obj["content"] = full_obj["content"]
            except json.JSONDecodeError:
                pass

        step_index = int(obj.get("step_index", idx))
        raw_content = str(obj.get("content") or "")
        is_user = obj.get("type") == "USER_INPUT"
        text = extract_user_input_text(raw_content) if is_user else raw_content.strip()
        if not text:
            continue
        ts = _parse_iso_ts(obj.get("created_at"), fallback_ts)
        history.append(
            {
                "id": f"tr-{pane_id}-{step_index}",
                "channel_id": f"herdr:{pane_id}",
                "sender": "user" if is_user else display_name,
                "target_agent": display_name if is_user else "user",
                "mode": "transcript",
                "content": text,
                "status": "done",
                "created_at": ts,
                "meta": {
                    "pane_id": pane_id,
                    "conversation_id": session_id,
                    "step_index": step_index,
                    "from_transcript": True,
                },
            }
        )
    return history


def get_latest_transcript_reply(
    session_id: str,
    *,
    after_step: int = -1,
    brain_dir: Path | None = None,
    machine: str = "",
) -> tuple[int, str, int]:
    """Return `(reply_step_index, reply_text, max_step)` from transcript steps after `after_step`."""
    steps = read_transcript_steps(session_id, brain_dir=brain_dir, machine=machine)
    max_step = max((int(s.get("step_index", -1)) for s in steps), default=-1)
    reply_step = -1
    reply_text = ""
    for s in steps:
        idx = int(s.get("step_index", -1))
        if idx > after_step and s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE":
            txt = (s.get("content") or "").strip()
            if txt:
                reply_step = idx
                reply_text = txt
    return reply_step, reply_text, max_step


DEFAULT_OMO_SESSIONS_DIR = Path.home() / ".omo" / "agent" / "sessions"


def _omo_cwd_slug(cwd: str) -> str:
    cleaned = str(cwd or "").strip().strip("/")
    return f"--{cleaned.replace('/', '-')}--" if cleaned else "----"


def find_omo_session_file(
    cwd: str,
    *,
    omo_sessions_dir: Path | None = None,
) -> Path | None:
    """Locate the newest non-empty OmO JSONL session file for `cwd`."""
    if not cwd:
        return None
    base_dir = omo_sessions_dir or DEFAULT_OMO_SESSIONS_DIR
    if not base_dir.is_dir():
        return None

    candidates: list[str] = [_omo_cwd_slug(cwd)]
    try:
        real_slug = _omo_cwd_slug(os.path.realpath(cwd))
        if real_slug not in candidates:
            candidates.append(real_slug)
    except OSError:
        pass

    newest_path: Path | None = None
    newest_mtime = -1.0
    for slug in candidates:
        sdir = base_dir / slug
        if not sdir.is_dir():
            continue
        for jf in sdir.glob("*.jsonl"):
            if not jf.is_file():
                continue
            try:
                st = jf.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            if st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime
                newest_path = jf
    return newest_path


def _extract_omo_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p.strip()).strip()
    return ""


def read_omo_session_steps(
    session_path: Path,
    *,
    min_line: int = -1,
) -> tuple[str, list[dict[str, Any]], int]:
    """Read structured user/assistant turns from an OmO JSONL file (`thinking` blocks stripped)."""
    if not session_path.is_file():
        return "", [], -1
    try:
        lines = session_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", [], -1

    try:
        fallback_ts = float(session_path.stat().st_mtime)
    except OSError:
        fallback_ts = time.time()

    session_id = session_path.stem
    steps: list[dict[str, Any]] = []
    max_line = len(lines) - 1

    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        if idx == 0 and obj.get("type") == "session":
            sid = str(obj.get("id") or "").strip()
            if sid:
                session_id = sid
            continue

        if idx <= min_line or obj.get("type") != "message":
            continue

        msg = obj.get("message")
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        ts = _parse_iso_ts(obj.get("timestamp"), fallback_ts)

        if role == "user":
            txt = _extract_omo_text_blocks(msg.get("content"))
            if txt:
                steps.append(
                    {
                        "step_index": idx,
                        "role": "user",
                        "kind": "user",
                        "content": txt,
                        "created_at": ts,
                    }
                )
        elif role == "assistant":
            txt = _extract_omo_text_blocks(msg.get("content"))
            stop_reason = str(msg.get("stopReason") or "")
            if stop_reason == "toolUse" and not txt:
                continue
            if stop_reason == "stop" and txt:
                steps.append(
                    {
                        "step_index": idx,
                        "role": "assistant",
                        "kind": "final_reply",
                        "content": txt,
                        "created_at": ts,
                    }
                )
            elif stop_reason in {"error", "aborted"}:
                err_msg = str(msg.get("errorMessage") or txt or "").strip()
                if err_msg:
                    steps.append(
                        {
                            "step_index": idx,
                            "role": "assistant",
                            "kind": "error_reply",
                            "content": f"⚠️ {err_msg}",
                            "created_at": ts,
                        }
                    )
            elif txt and stop_reason != "toolUse":
                steps.append(
                    {
                        "step_index": idx,
                        "role": "assistant",
                        "kind": "final_reply",
                        "content": txt,
                        "created_at": ts,
                    }
                )

    return session_id, steps, max_line


def read_omo_transcript_history(
    cwd: str,
    pane_id: str,
    display_name: str,
    *,
    limit: int = 30,
    omo_sessions_dir: Path | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Return latest `limit` OmO conversation turns formatted as ACC history messages."""
    spath = find_omo_session_file(cwd, omo_sessions_dir=omo_sessions_dir)
    if not spath:
        return "", []
    session_id, steps, _ = read_omo_session_steps(spath)
    if not steps:
        return session_id, []

    selected = steps[-max(1, limit) :]
    history: list[dict[str, Any]] = []
    for s in selected:
        is_user = s["kind"] == "user"
        step_index = int(s["step_index"])
        history.append(
            {
                "id": f"omo-{pane_id}-{step_index}",
                "channel_id": f"herdr:{pane_id}",
                "sender": "user" if is_user else display_name,
                "target_agent": display_name if is_user else "user",
                "mode": "transcript",
                "content": s["content"],
                "status": "error" if s["kind"] == "error_reply" else "done",
                "created_at": s["created_at"],
                "meta": {
                    "pane_id": pane_id,
                    "conversation_id": session_id,
                    "step_index": step_index,
                    "from_transcript": True,
                },
            }
        )
    return session_id, history


def get_latest_omo_reply(
    cwd: str,
    *,
    after_step: int = -1,
    omo_sessions_dir: Path | None = None,
) -> tuple[int, str, int, str]:
    """Return `(reply_step, reply_text, max_line, session_id)` from newest OmO session JSONL."""
    spath = find_omo_session_file(cwd, omo_sessions_dir=omo_sessions_dir)
    if not spath:
        return -1, "", -1, ""
    session_id, steps, max_line = read_omo_session_steps(spath, min_line=after_step)
    reply_step = -1
    reply_text = ""
    for s in steps:
        if s["kind"] == "final_reply":
            reply_step = int(s["step_index"])
            reply_text = str(s["content"])
    return reply_step, reply_text, max_line, session_id


def find_matching_user_input_step(
    session_id: str,
    prompt_text: str,
    *,
    brain_dir: Path | None = None,
    machine: str = "",
) -> int:
    """Find the most recent USER_INPUT step index matching `prompt_text`."""
    needle = " ".join((prompt_text or "").split())[:60].strip()
    if not needle:
        return -1
    steps = read_transcript_steps(session_id, brain_dir=brain_dir, machine=machine)
    for s in reversed(steps):
        if s.get("type") == "USER_INPUT":
            normalized = " ".join(str(s.get("content") or "").split())
            if needle in normalized:
                return int(s.get("step_index", -1))
    return -1


def parse_ask_question_args(raw_args: Any) -> list[dict[str, Any]]:
    """Parse `ask_question` tool args (`questions` JSON string or list) into normalized dicts."""
    if not isinstance(raw_args, dict):
        return []
    raw_q = raw_args.get("questions")
    if isinstance(raw_q, str):
        try:
            raw_q = json.loads(raw_q)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw_q, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_q:
        if not isinstance(item, dict):
            continue
        qtext = str(item.get("question") or "").strip()
        opts = [str(o) for o in (item.get("options") or []) if str(o).strip()]
        if not qtext or not opts:
            continue
        out.append(
            {
                "question": qtext,
                "options": opts,
                "is_multi_select": bool(item.get("is_multi_select", False)),
            }
        )
    return out


def extract_pending_ask_question_from_steps(
    steps: list[dict[str, Any]],
    session_id: str = "",
) -> dict[str, Any] | None:
    """Return pending `ask_question` payload iff no subsequent result/user step exists."""
    relevant = [
        s
        for s in steps
        if isinstance(s, dict) and s.get("type") in {"PLANNER_RESPONSE", "GENERIC", "USER_INPUT"}
    ]
    if not relevant:
        return None
    last = relevant[-1]
    if last.get("type") != "PLANNER_RESPONSE" or last.get("source") != "MODEL":
        return None
    for tc in last.get("tool_calls") or []:
        if isinstance(tc, dict) and tc.get("name") == "ask_question":
            questions = parse_ask_question_args(tc.get("args"))
            if questions:
                return {
                    "step_index": int(last.get("step_index", -1)),
                    "session_id": session_id,
                    "questions": questions,
                }
    return None


def detect_pending_ask_question(
    session_id: str,
    *,
    brain_dir: Path | None = None,
    machine: str = "",
) -> dict[str, Any] | None:
    """Fast-check whether the latest transcript step is an unanswered `ask_question` call."""
    if not session_id:
        return None
    if machine:
        steps = read_transcript_steps(session_id, brain_dir=brain_dir, machine=machine)
        return extract_pending_ask_question_from_steps(steps[-15:], session_id=session_id)

    compact_path = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not compact_path.exists():
        return None
    try:
        size = compact_path.stat().st_size
        if size > 65536:
            with compact_path.open("rb") as fh:
                fh.seek(-65536, os.SEEK_END)
                chunk = fh.read().decode("utf-8", "replace")
            raw_lines = chunk.splitlines()[1:]
        else:
            raw_lines = compact_path.read_text("utf-8", "replace").splitlines()
    except OSError:
        return None

    tail_steps: list[dict[str, Any]] = []
    for line in raw_lines[-25:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            tail_steps.append(obj)
    return extract_pending_ask_question_from_steps(tail_steps, session_id=session_id)


_APPROVAL_OPT_RE = re.compile(r"^\s*(?P<cur>[>❯●])?\s*(?P<num>\d+)\.\s+(?P<label>.+?)\s*$")
_APPROVAL_RULE_RE = re.compile(r"^\s*[─━═┄┅┈┉╌╍⎯\-_=]{10,}\s*$")


def _is_approval_footer_chrome(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if _APPROVAL_RULE_RE.match(s):
        return True
    low = s.lower()
    if low.startswith(("↑/↓", "esc to cancel", "auto ·", "shift+tab", "press enter", "enter to")):
        return True
    if "esc to cancel" in low and ("gemini" in low or "claude" in low or "auto ·" in low):
        return True
    return False


def extract_terminal_approval_prompt(screen_text: str, pane_id: str = "") -> dict[str, Any] | None:
    """Parse an interactive numbered approval prompt (`1. Yes / 2. No`) from `blocked` terminal screen."""
    if not screen_text:
        return None
    lines = ANSI_RE.sub("", screen_text).splitlines()
    if not lines:
        return None

    idx = len(lines) - 1
    bottom_limit = max(0, len(lines) - 42)
    while idx >= bottom_limit and _is_approval_footer_chrome(lines[idx]):
        idx -= 1
    if idx < bottom_limit:
        return None

    matched_rev: list[tuple[int, str, bool]] = []
    cont_lines: list[str] = []
    scan = idx
    while scan >= bottom_limit:
        raw = lines[scan]
        st = raw.strip()
        if not st:
            if matched_rev:
                break
            scan -= 1
            continue
        m = _APPROVAL_OPT_RE.match(raw)
        if m:
            num = int(m.group("num"))
            label = m.group("label").strip()
            if cont_lines:
                label = " ".join([label, *reversed(cont_lines)]).strip()
                cont_lines.clear()
            matched_rev.append((num, label, bool(m.group("cur"))))
            scan -= 1
            if num == 1:
                break
            continue
        if (
            matched_rev
            and len(cont_lines) < 3
            and not _APPROVAL_RULE_RE.match(st)
            and not st.endswith("?")
        ):
            cont_lines.append(st)
            scan -= 1
            continue
        break

    if not (2 <= len(matched_rev) <= 8):
        return None

    matched = list(reversed(matched_rev))
    if [n for n, _, _ in matched] != list(range(1, len(matched) + 1)):
        return None

    options = [lbl for _, lbl, _ in matched]
    default_index = next((i for i, (_, _, is_cur) in enumerate(matched) if is_cur), 0)

    title = "실행 승인"
    t_idx = scan
    while t_idx >= max(0, scan - 4):
        cand = lines[t_idx].strip()
        if cand and not _APPROVAL_RULE_RE.match(cand):
            title = cand
            t_idx -= 1
            break
        t_idx -= 1

    detail_rev: list[str] = []
    detail_floor = max(0, t_idx - 14)
    for d_idx in range(t_idx, detail_floor - 1, -1):
        s = lines[d_idx].rstrip()
        st = s.strip()
        if not st:
            if detail_rev and detail_rev[-1] != "":
                detail_rev.append("")
            continue
        if _APPROVAL_RULE_RE.match(st):
            continue
        if st in {"Command", "Permission Request"}:
            break
        if st.startswith(("○ ", "▸ ", "● ", "⎿")):
            break
        detail_rev.append(s)

    while detail_rev and detail_rev[-1] == "":
        detail_rev.pop()
    detail_lines = list(reversed(detail_rev))
    while detail_lines and detail_lines[-1] == "":
        detail_lines.pop()
    detail = "\n".join(detail_lines[:10])[:700].strip()

    sig_src = f"{pane_id}|{title}|{'|'.join(options)}|{detail[:160]}"
    prompt_id = hashlib.sha1(sig_src.encode("utf-8", "ignore")).hexdigest()[:12]

    return {
        "kind": "approval",
        "prompt_id": prompt_id,
        "pane_id": pane_id,
        "title": title,
        "detail": detail,
        "default_index": default_index,
        "questions": [
            {
                "question": title,
                "options": options,
                "is_multi_select": False,
            }
        ],
    }


def detect_terminal_approval_prompt(pane_id: str) -> dict[str, Any] | None:
    """Read terminal tail for a `blocked` pane and extract interactive approval prompt if present."""
    if not pane_id:
        return None
    scr = read_herdr_pane(pane_id, 55)
    if not scr.get("ok"):
        return None
    return extract_terminal_approval_prompt(scr.get("text", ""), pane_id=pane_id)


def _normalize_step_status(raw: Any) -> str:
    val = str(raw or "pending").strip().lower()
    if val in {"done", "completed", "complete"}:
        return "done"
    if val in {"in_progress", "running", "active"}:
        return "in_progress"
    return "pending"


def extract_task_steps_from_steps(
    steps: list[dict[str, Any]],
    session_id: str = "",
) -> dict[str, Any] | None:
    """Return latest `update_steps` checklist for the active turn, or None if not present."""
    if not steps:
        return None
    last_user_idx = -1
    for i, s in enumerate(steps):
        if isinstance(s, dict) and s.get("type") == "USER_INPUT":
            last_user_idx = i
    scoped = steps[last_user_idx + 1 :] if last_user_idx >= 0 else steps

    for s in reversed(scoped):
        if not isinstance(s, dict):
            continue
        if s.get("type") != "PLANNER_RESPONSE" or s.get("source") != "MODEL":
            continue
        for tc in reversed(s.get("tool_calls") or []):
            if not isinstance(tc, dict) or tc.get("name") != "update_steps":
                continue
            args = tc.get("args") or {}
            raw_steps = args.get("steps") if isinstance(args, dict) else None
            if isinstance(raw_steps, str):
                try:
                    raw_steps = json.loads(raw_steps)
                except json.JSONDecodeError:
                    raw_steps = None
            if not isinstance(raw_steps, list):
                continue
            normalized: list[dict[str, str]] = []
            for item in raw_steps:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or item.get("step") or item.get("label") or "").strip()
                if not title:
                    continue
                normalized.append({"status": _normalize_step_status(item.get("status")), "title": title})
            if normalized:
                return {
                    "step_index": int(s.get("step_index", -1)),
                    "session_id": session_id,
                    "done": sum(1 for it in normalized if it["status"] == "done"),
                    "total": len(normalized),
                    "current": next((it["title"] for it in normalized if it["status"] == "in_progress"), ""),
                    "steps": normalized,
                }
    return None


def detect_active_task_steps(
    session_id: str,
    *,
    brain_dir: Path | None = None,
    machine: str = "",
) -> dict[str, Any] | None:
    """Read tail of transcript.jsonl (local or remote SSH) and extract latest `update_steps`."""
    if not session_id:
        return None

    raw_lines: list[str]
    if machine:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", session_id):
            return None
        rc, out, _ = _ssh_run(
            machine,
            f"tail -n 80 ~/.gemini/antigravity-cli/brain/{session_id}/.system_generated/logs/transcript.jsonl 2>/dev/null",
            timeout=5.0,
        )
        if rc != 0 or not out:
            return None
        raw_lines = out.splitlines()
    else:
        compact_path = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not compact_path.exists():
            return None
        try:
            size = compact_path.stat().st_size
            if size > 131072:
                with compact_path.open("rb") as fh:
                    fh.seek(-131072, os.SEEK_END)
                    chunk = fh.read().decode("utf-8", "replace")
                raw_lines = chunk.splitlines()[1:]
            else:
                raw_lines = compact_path.read_text("utf-8", "replace").splitlines()
        except OSError:
            return None

    tail_steps: list[dict[str, Any]] = []
    for line in raw_lines[-80:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            tail_steps.append(obj)
    return extract_task_steps_from_steps(tail_steps, session_id=session_id)


_BG_TASK_START_RE = re.compile(
    r"^(?:Created At:[^\n]*\n)?Tool is running as a background task with task id:\s*([A-Za-z0-9._:/-]+)\s*(?:\n|$)"
)
_BG_TIMER_DESC_RE = re.compile(r"^Timer:\s*([^,\n]+)", re.IGNORECASE)
_BG_TIMER_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)(?![a-z])", re.IGNORECASE)
_BG_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9._:/-]+)")
_BG_CREATED_AT_RE = re.compile(r"^Created At:\s*([^\n]+)")
_BG_TASK_DONE_RE = re.compile(
    r'Task id\s+"([^"]+)"\s+(?:finished|completed|failed|cancelled|canceled|stopped|killed|exited|timed out)',
    re.IGNORECASE,
)
_BG_TASK_STILL_RE = re.compile(
    r"sender=([^\s]+).*?Background command is still running",
    re.IGNORECASE | re.DOTALL,
)


def _parse_timer_duration_sec(raw: str) -> int:
    """Parse timer duration strings like '30s', '3m', '1m 30s', '1h 2m 3s', '1h30m', '90' into seconds."""
    txt = str(raw or "").strip()
    if not txt:
        return 0
    if re.fullmatch(r"\d+(?:\.\d+)?", txt):
        return int(float(txt))
    matches = _BG_TIMER_UNIT_RE.findall(txt)
    if not matches:
        return 0
    unit_sec = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
    total = 0.0
    for num_str, unit in matches:
        total += float(num_str) * unit_sec[unit.lower()]
    return int(total)


def _unquote_tool_arg(val: Any) -> str:
    """Decode transcript tool_calls arg values that may be JSON-encoded strings."""
    if val is None:
        return ""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                parsed = json.loads(s)
                if isinstance(parsed, str):
                    return parsed.strip()
            except Exception:
                return s[1:-1].strip()
        return s
    return str(val).strip()


def _task_id_matches(target: str, candidate: str) -> bool:
    """Match full '<conv>/task-N' or short 'task-N' task identifiers safely."""
    if not target or not candidate:
        return False
    if target == candidate:
        return True
    if "/" not in target and candidate.endswith("/" + target):
        return True
    if "/" not in candidate and target.endswith("/" + candidate):
        return True
    return False


def _parse_iso_utc_ts(raw: str) -> float:
    from datetime import datetime

    txt = (raw or "").strip()
    if not txt:
        return 0.0
    try:
        return datetime.fromisoformat(txt.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def extract_active_background_tasks_from_steps(
    steps: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
    max_idle_sec: float = 2700.0,
) -> list[dict[str, Any]]:
    """Return active (uncompleted, non-daemon, non-stale) background tasks since the last USER_INPUT."""
    if not steps:
        return []
    now = float(now_ts if now_ts is not None else time.time())
    last_user_idx = -1
    for i, s in enumerate(steps):
        if isinstance(s, dict) and s.get("type") == "USER_INPUT":
            last_user_idx = i
    scoped = steps[last_user_idx + 1 :] if last_user_idx >= 0 else steps

    started: dict[str, dict[str, Any]] = {}
    finished_ids: set[str] = set()
    daemon_descs: set[str] = set()
    pending_schedules: list[dict[str, Any]] = []

    for s in scoped:
        if not isinstance(s, dict):
            continue
        stype = s.get("type")
        source = s.get("source")
        content = str(s.get("content") or "")

        if stype == "PLANNER_RESPONSE" and source == "MODEL":
            for tc in s.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "")
                args = tc.get("args") or {}
                if not isinstance(args, dict):
                    continue
                if tname in {"run_command", "schedule"}:
                    is_daemon_raw = _unquote_tool_arg(args.get("IsDaemon")).lower()
                    if args.get("IsDaemon") is True or is_daemon_raw == "true":
                        hint = _unquote_tool_arg(args.get("CommandLine") or args.get("Prompt"))
                        if hint:
                            daemon_descs.add(hint.splitlines()[0][:80])
                        continue
                    if tname == "schedule":
                        prompt_str = _unquote_tool_arg(args.get("Prompt"))
                        dur_raw = _unquote_tool_arg(args.get("DurationSeconds"))
                        dur_sec = 0
                        if dur_raw:
                            try:
                                dur_sec = max(0, int(float(dur_raw)))
                            except (ValueError, TypeError):
                                dur_sec = 0
                        cond_raw = _unquote_tool_arg(args.get("TimerCondition"))
                        cond_lower = cond_raw.lower()
                        if not cond_raw or cond_lower == "never":
                            timer_cond = ""
                        elif cond_lower == "any":
                            timer_cond = "any"
                        else:
                            timer_cond = cond_raw
                        pending_schedules.append(
                            {
                                "prompt": prompt_str,
                                "duration_sec": dur_sec,
                                "timer_condition": timer_cond,
                            }
                        )
                elif tname == "manage_task" and _unquote_tool_arg(args.get("Action")).lower() == "kill":
                    tid = _unquote_tool_arg(args.get("TaskId"))
                    if tid:
                        finished_ids.add(tid)
            continue

        if stype == "GENERIC":
            m = _BG_TASK_START_RE.match(content)
            if m:
                tid = m.group(1).strip()
                desc = ""
                m_desc = re.search(r"Task Description:\s*(.+)", content)
                if m_desc:
                    desc = m_desc.group(1).strip()[:120]
                if desc and any(d and (d in desc or desc in d) for d in daemon_descs):
                    continue
                ts = _parse_iso_utc_ts(str(s.get("created_at") or ""))
                if ts <= 0:
                    m_ca = _BG_CREATED_AT_RE.match(content)
                    if m_ca:
                        ts = _parse_iso_utc_ts(m_ca.group(1).strip())
                m_timer = _BG_TIMER_DESC_RE.match(desc)
                is_timer = bool(m_timer) or desc.lower().startswith("timer:")
                timer_sec = _parse_timer_duration_sec(m_timer.group(1)) if m_timer else 0
                timer_condition = ""
                if is_timer:
                    matched_sched: dict[str, Any] | None = None
                    m_prompt = re.search(r",\s*Prompt:\s*(.+)$", desc)
                    desc_prompt = m_prompt.group(1).strip() if m_prompt else ""
                    if desc_prompt:
                        for idx, sched in enumerate(pending_schedules):
                            sp = str(sched.get("prompt") or "").strip()
                            if not sp:
                                continue
                            sp_first = sp.splitlines()[0].strip()
                            if (
                                sp == desc_prompt
                                or sp.startswith(desc_prompt)
                                or desc_prompt.startswith(sp_first)
                            ):
                                matched_sched = pending_schedules.pop(idx)
                                break
                    elif pending_schedules:
                        matched_sched = pending_schedules.pop(0)
                    if matched_sched is not None:
                        if timer_sec <= 0:
                            timer_sec = int(matched_sched.get("duration_sec") or 0)
                        timer_condition = str(matched_sched.get("timer_condition") or "")
                started[tid] = {
                    "task_id": tid,
                    "description": desc,
                    "started_at": ts,
                    "last_seen_at": ts,
                    "_is_timer": is_timer,
                    "_timer_sec": timer_sec,
                    "_timer_condition": timer_condition,
                }
            continue

        if stype == "SYSTEM_MESSAGE":
            for tid in _BG_TASK_DONE_RE.findall(content):
                finished_ids.add(tid.strip())
            m_sender = _BG_SENDER_RE.search(content)
            msg_sender = m_sender.group(1).strip() if m_sender else ""
            if re.search(r"(?:finished with result|cancelled|canceled|killed|exited|timed out)", content, re.IGNORECASE):
                if msg_sender:
                    finished_ids.add(msg_sender)
            m_still = _BG_TASK_STILL_RE.search(content)
            if m_still:
                tid = m_still.group(1).strip()
                if tid in started:
                    ts = _parse_iso_utc_ts(str(s.get("created_at") or ""))
                    if ts > 0:
                        started[tid]["last_seen_at"] = max(float(started[tid].get("last_seen_at") or 0.0), ts)
            elif msg_sender and msg_sender in started and started[msg_sender].get("_is_timer"):
                finished_ids.add(msg_sender)

            for timer_tid, timer_info in started.items():
                if timer_tid in finished_ids or not timer_info.get("_is_timer"):
                    continue
                cond = str(timer_info.get("_timer_condition") or "")
                if not cond:
                    continue
                if cond == "any":
                    finished_ids.add(timer_tid)
                elif _task_id_matches(cond, msg_sender) or any(
                    _task_id_matches(cond, fid) for fid in finished_ids
                ):
                    finished_ids.add(timer_tid)

    active: list[dict[str, Any]] = []
    for tid, info in started.items():
        if any(_task_id_matches(tid, fid) for fid in finished_ids):
            continue
        if info.get("_is_timer"):
            cond = str(info.get("_timer_condition") or "")
            if cond and cond != "any" and any(_task_id_matches(cond, fid) for fid in finished_ids):
                continue
            timer_sec = int(info.get("_timer_sec") or 0)
            started_at = float(info.get("started_at") or 0.0)
            if timer_sec > 0 and started_at > 0 and (now - started_at) > (timer_sec + 30.0):
                continue
        last_seen = float(info.get("last_seen_at") or 0.0)
        if last_seen > 0 and (now - last_seen) > max_idle_sec:
            continue
        active.append({k: v for k, v in info.items() if not k.startswith("_")})
    return active


def detect_active_background_tasks(
    session_id: str,
    *,
    brain_dir: Path | None = None,
    max_idle_sec: float = 2700.0,
) -> list[dict[str, Any]]:
    """Read tail of local transcript.jsonl and return active background tasks."""
    if not session_id:
        return []
    compact_path = (brain_dir or BRAIN_DIR) / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not compact_path.exists():
        return []
    try:
        size = compact_path.stat().st_size
        if size > 131072:
            with compact_path.open("rb") as fh:
                fh.seek(-131072, os.SEEK_END)
                chunk = fh.read().decode("utf-8", "replace")
            raw_lines = chunk.splitlines()[1:]
        else:
            raw_lines = compact_path.read_text("utf-8", "replace").splitlines()
    except OSError:
        return []

    tail_steps: list[dict[str, Any]] = []
    for line in raw_lines[-100:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            tail_steps.append(obj)
    return extract_active_background_tasks_from_steps(tail_steps, max_idle_sec=max_idle_sec)


def _format_pane_display_name(
    raw_title: str,
    task_title: str,
    agent_kind: str,
    *,
    machine: str = "",
    cwd: str = "",
    account: str = "",
) -> str:
    clean_title = raw_title.strip()
    m = re.match(r"^\[([^\]]+)\]\s*agy$", clean_title, re.IGNORECASE)
    if m:
        base = m.group(1)
    elif agent_kind == "shell":
        cwd_leaf = Path(cwd.rstrip("/")).name if cwd else ""
        base = clean_title or (f"{machine} · {cwd_leaf}" if machine and cwd_leaf else cwd_leaf) or (f"{machine} 터미널" if machine else "터미널")
    elif machine and account:
        base = f"{machine} · {account}"
    elif machine:
        base = machine
    elif account:
        base = account
    else:
        base = clean_title or agent_kind
    if base.startswith("OmO"):
        base = "OmO"
    if task_title:
        short_task = task_title[:24] + ("…" if len(task_title) > 24 else "")
        return f"{base} · {short_task}"
    return base


def list_enabled_herdr_machines(*, bypass_cache: bool = False) -> list[str]:
    """Return enabled remote Herdr SSH machine labels (e.g. `['remote-host']`), cached to avoid stall."""
    global _REMOTE_MACHINES_CACHE
    now = time.monotonic()
    if not bypass_cache and _REMOTE_MACHINES_CACHE[1] and (now - _REMOTE_MACHINES_CACHE[0]) <= 30.0:
        return list(_REMOTE_MACHINES_CACHE[1])
    machines: list[str] = []
    try:
        proc = subprocess.run(
            [HERDR_BIN, "machine", "list"],
            capture_output=True,
            text=True,
            env=_herdr_env(),
            timeout=4,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            for line in proc.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 3 and parts[-1].lower() == "enabled":
                    machines.append(parts[1])
    except Exception:
        return []
    if machines:
        _REMOTE_MACHINES_CACHE = (now, machines)
    return machines


def _fetch_herdr_scope_panes(
    *,
    machine: str = "",
    tab_order_base: int = 0,
    brain_dir: Path | None = None,
    bypass_remote_cache: bool = False,
) -> list[dict[str, Any]]:
    env = _herdr_env()
    timeout_sec = 8 if machine else 6
    tab_meta: dict[str, tuple[int, str]] = {}
    ws_meta: dict[str, str] = {}
    try:
        proc_ws = subprocess.run(
            [HERDR_BIN, *_herdr_cmd_args(machine, ["workspace", "list"])],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_sec,
        )
        if proc_ws.returncode == 0 and proc_ws.stdout.strip():
            wdata = json.loads(proc_ws.stdout)
            for w in (wdata.get("result") or {}).get("workspaces") or []:
                wid = str(w.get("workspace_id") or "")
                wlabel = str(w.get("label") or "").strip()
                if wid and wlabel:
                    ws_meta[wid] = wlabel
    except Exception:
        pass
    try:
        proc_tabs = subprocess.run(
            [HERDR_BIN, *_herdr_cmd_args(machine, ["tab", "list"])],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_sec,
        )
        if proc_tabs.returncode == 0 and proc_tabs.stdout.strip():
            tdata = json.loads(proc_tabs.stdout)
            for t_idx, t in enumerate((tdata.get("result") or {}).get("tabs") or []):
                tid = str(t.get("tab_id") or "")
                if tid:
                    tlabel = str(t.get("label") or tid).strip()
                    tab_meta[tid] = (t_idx, tlabel)
    except Exception:
        pass

    proc_panes = subprocess.run(
        [HERDR_BIN, *_herdr_cmd_args(machine, ["pane", "list"])],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout_sec,
    )
    raw_items: list[dict[str, Any]] = []
    if proc_panes.returncode == 0 and proc_panes.stdout.strip():
        pdata = json.loads(proc_panes.stdout)
        raw_items = [p for p in ((pdata.get("result") or {}).get("panes") or []) if p.get("pane_id")]
    elif not machine:
        proc_agents = subprocess.run(
            [HERDR_BIN, "agent", "list"],
            capture_output=True,
            text=True,
            env=env,
            timeout=6,
        )
        if proc_agents.returncode != 0:
            return []
        adata = json.loads(proc_agents.stdout)
        raw_items = (adata.get("result") or {}).get("agents") or []

    base_brain = brain_dir or BRAIN_DIR
    per_tab_counts: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    remote_latest: tuple[str, float] | None = None
    remote_account_email: str | None = None
    local_account_email: str | None = None
    local_candidates: list[dict[str, Any]] | None = None
    used_local_sessions: set[str] = {
        str((ag.get("agent_session") or {}).get("value") or "").strip()
        for ag in raw_items
        if isinstance(ag.get("agent_session"), dict) and (ag.get("agent_session") or {}).get("value")
    }

    for ag in raw_items:
        sess = ag.get("agent_session") or {}
        session_id = sess.get("value", "") if isinstance(sess, dict) else ""
        raw_title = ag.get("terminal_title_stripped") or ag.get("terminal_title") or ag.get("label") or ""
        task_title = (ag.get("title") or ag.get("display_agent") or "").strip()
        raw_agent = str(ag.get("agent") or "").strip()
        agent_kind = raw_agent or "shell"
        raw_tab_id = str(ag.get("tab_id") or "")
        if raw_tab_id and raw_tab_id not in tab_meta:
            tab_meta[raw_tab_id] = (len(tab_meta), raw_tab_id)
        local_tab_order, tlabel = tab_meta.get(raw_tab_id, (999, ""))
        pane_order = per_tab_counts.get(raw_tab_id, 0)
        per_tab_counts[raw_tab_id] = pane_order + 1

        raw_pane_id = str(ag.get("pane_id") or "")
        pane_id = f"{machine}@{raw_pane_id}" if machine else raw_pane_id
        tab_id = f"{machine}@{raw_tab_id}" if machine and raw_tab_id else raw_tab_id
        tab_label = f"{machine} · {tlabel}" if machine else tlabel
        pane_label = str(ag.get("label") or "").strip()
        workspace_label = ws_meta.get(str(ag.get("workspace_id") or ""), "")
        cwd_str = str(ag.get("cwd") or "").strip()
        cwd_leaf = Path(cwd_str.rstrip("/\\")).name if cwd_str else ""
        non_generic_title = (
            ""
            if re.match(r"^(?:windows\s+powershell|powershell|cmd(?:\.exe)?)(?:\s+[\d.]+)?$", raw_title.strip(), re.IGNORECASE)
            else raw_title.strip()
        )
        meaningful_tab = "" if (not tlabel or tlabel.isdigit() or tlabel == raw_tab_id) else tlabel
        terminal_name = pane_label or workspace_label or meaningful_tab or cwd_leaf or non_generic_title or raw_pane_id

        last_activity_at = 0.0
        raw_agent_status = "shell" if agent_kind == "shell" else ag.get("agent_status", "idle")
        orig_terminal_status = raw_agent_status
        is_turn_active = raw_agent_status not in {"idle", "done", "shell"}
        active_bg_tasks: list[dict[str, Any]] = []
        is_fresh_title = task_title.strip().lower() == "what is your project"
        is_fresh_agy = False
        if agent_kind == "agy" and not is_turn_active and is_fresh_title:
            # `herdr` can retain the previous `agent_session` across `/new` (and server restarts)
            # while the TUI title is already reset to "What Is Your Project".
            session_id = ""
            is_fresh_agy = True
            _PANE_MAIN_SESSION_CACHE.pop(pane_id, None)
        if not machine and agent_kind == "agy" and not session_id:
            if is_turn_active:
                _PANE_FRESH_AGY_CACHE.pop(pane_id, None)
            else:
                is_fresh_agy = (
                    is_fresh_title
                    or (pane_id in _PANE_RESET_SESSION)
                    or _is_herdr_pane_fresh_agy(pane_id)
                )
            if is_fresh_agy:
                _PANE_MAIN_SESSION_CACHE.pop(pane_id, None)
            else:
                if local_candidates is None:
                    local_candidates = _load_local_agy_session_candidates(base_brain)
                matched_sid, matched_title = _match_local_agy_session(
                    local_candidates,
                    used_local_sessions,
                    cwd=str(ag.get("cwd") or ""),
                    is_active=is_turn_active,
                )
                if matched_sid:
                    session_id = matched_sid
                    if not task_title and matched_title:
                        task_title = matched_title

        reset_old_sid = _PANE_RESET_SESSION.get(pane_id, "")
        if reset_old_sid:
            if session_id == reset_old_sid:
                session_id = ""
                if not is_turn_active:
                    is_fresh_agy = True
            elif session_id:
                _PANE_RESET_SESSION.pop(pane_id, None)

        pending_question: dict[str, Any] | None = None
        task_steps: dict[str, Any] | None = None
        transcript_usage: dict[str, Any] | None = None
        pane_account = ""
        pane_account_email = ""
        if machine:
            if agent_kind == "agy":
                if remote_latest is None:
                    remote_latest = discover_remote_latest_session(machine, bypass_cache=bypass_remote_cache)
                if remote_account_email is None:
                    remote_account_email = discover_remote_agy_account(machine, bypass_cache=bypass_remote_cache)
                if remote_account_email and "@" in remote_account_email:
                    pane_account_email = remote_account_email
                    pane_account = remote_account_email.split("@", 1)[0].lower()
                skip_remote_fallback = not is_turn_active and (is_fresh_title or pane_id in _PANE_RESET_SESSION)
                if not session_id and not skip_remote_fallback and remote_latest[0] and remote_latest[0] != reset_old_sid:
                    session_id = remote_latest[0]
                if session_id:
                    _PANE_MAIN_SESSION_CACHE[pane_id] = session_id
                elif not skip_remote_fallback:
                    cached_sid = _PANE_MAIN_SESSION_CACHE.get(pane_id, "")
                    if cached_sid and cached_sid != reset_old_sid:
                        session_id = cached_sid
                last_activity_at = remote_latest[1]
                if raw_agent_status == "blocked":
                    pending_question = detect_terminal_approval_prompt(pane_id)
                if session_id and is_turn_active:
                    task_steps = detect_active_task_steps(session_id, brain_dir=base_brain, machine=machine)
        elif session_id:
            if agent_kind == "agy":
                m_acc = re.match(r"^\[([^\]]+)\]\s*agy$", raw_title.strip(), re.IGNORECASE)
                if m_acc:
                    pane_account = m_acc.group(1).strip().lower()
            if agent_kind == "agy" and is_subagent_transcript(session_id, brain_dir=base_brain):
                session_id = _PANE_MAIN_SESSION_CACHE.get(pane_id, "")
            elif agent_kind == "agy":
                _PANE_MAIN_SESSION_CACHE[pane_id] = session_id

            if session_id:
                tp = base_brain / session_id / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    if tp.exists():
                        last_activity_at = tp.stat().st_mtime
                except OSError:
                    pass
                if agent_kind == "agy":
                    if (
                        raw_agent_status == "done"
                        and last_activity_at > 0
                        and (time.time() - last_activity_at) <= 2700.0
                    ):
                        active_bg_tasks = detect_active_background_tasks(session_id, brain_dir=base_brain)
                        if active_bg_tasks:
                            raw_agent_status = "working"
                            is_turn_active = True
                    if raw_agent_status == "blocked":
                        pending_question = detect_terminal_approval_prompt(pane_id)
                    if pending_question is None:
                        pending_question = detect_pending_ask_question(session_id, brain_dir=base_brain)
                    if is_turn_active:
                        task_steps = detect_active_task_steps(session_id, brain_dir=base_brain)
                    comp_base = _PANE_COMPACT_BASELINE.get(pane_id)
                    if comp_base and comp_base[0] != session_id:
                        _PANE_COMPACT_BASELINE.pop(pane_id, None)
                        comp_base = None
                    transcript_usage = get_transcript_usage(
                        session_id,
                        brain_dir=base_brain,
                        baseline=comp_base[1:] if comp_base else None,
                    )
            elif agent_kind == "agy" and raw_agent_status == "blocked":
                pending_question = detect_terminal_approval_prompt(pane_id)
        elif agent_kind == "agy":
            if raw_agent_status == "blocked":
                pending_question = detect_terminal_approval_prompt(pane_id)
            if is_fresh_agy or pane_id in _PANE_RESET_SESSION:
                transcript_usage = {
                    "user_turns": 0,
                    "steps": 0,
                    "full_kb": 0.0,
                    "pct": 0,
                    "level": "ok",
                    "recommended_action": "",
                }
        if not pane_account and agent_kind == "agy":
            m_acc = re.match(r"^\[([^\]]+)\]\s*agy$", raw_title.strip(), re.IGNORECASE)
            if m_acc:
                pane_account = m_acc.group(1).strip().lower()
        if not machine and agent_kind == "agy" and not pane_account_email:
            if local_account_email is None:
                from .cockpit_service import discover_local_agy_email

                local_account_email = discover_local_agy_email()
            if local_account_email and "@" in local_account_email:
                pane_account_email = local_account_email
                if not pane_account:
                    pane_account = local_account_email.split("@", 1)[0].lower()

        agent_status = raw_agent_status
        if pending_question is not None and raw_agent_status != "blocked":
            agent_status = "needs_input"

        try:
            revision = int(ag.get("revision")) if ag.get("revision") is not None else -1
        except (TypeError, ValueError):
            revision = -1
        pane_model = detect_herdr_pane_model(
            pane_id,
            agent_kind,
            revision=revision,
            session_id=session_id,
            brain_dir=base_brain,
            machine=machine,
        )

        out.append(
            {
                "pane_id": pane_id,
                "machine": machine,
                "agent": agent_kind,
                "agent_status": agent_status,
                "raw_agent_status": orig_terminal_status,
                "background_tasks": active_bg_tasks or None,
                "title": raw_title,
                "terminal_name": terminal_name,
                "pane_label": pane_label,
                "workspace_label": workspace_label,
                "task_title": task_title,
                "account": pane_account,
                "account_email": pane_account_email,
                "model": pane_model,
                "effort": extract_pane_effort(pane_model),
                "display_name": _format_pane_display_name(
                    raw_title,
                    task_title,
                    agent_kind,
                    machine=machine,
                    cwd=ag.get("cwd", ""),
                    account=pane_account,
                ),
                "session_id": session_id,
                "cwd": ag.get("cwd", ""),
                "tab_id": tab_id,
                "tab_label": tab_label,
                "tab_order": tab_order_base + local_tab_order,
                "pane_order": pane_order,
                "last_activity_at": last_activity_at,
                "focused": bool(ag.get("focused", False)),
                "pending_question": pending_question,
                "task_steps": task_steps,
                "transcript_usage": transcript_usage,
            }
        )
    return out


def _normalize_fs_path(raw_path: str) -> str:
    s = str(raw_path or "").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        path_part = unquote(parsed.path or "")
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        s = path_part
    try:
        return os.path.normcase(os.path.normpath(s))
    except Exception:
        return s.lower()


def _load_local_agy_session_candidates(brain_dir: Path) -> list[dict[str, Any]]:
    """Return recent local `agy` sessions from `conversation_summaries.db` keyed with normalized workspaces."""
    db_path = brain_dir.parent / "conversation_summaries.db"
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                """
                SELECT conversation_id, workspace_uris, status, last_modified_time, title
                FROM conversation_summaries
                WHERE step_count > 0 AND COALESCE(killed, 0) = 0
                ORDER BY last_modified_time DESC
                LIMIT 40
                """
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for cid, raw_uris, status, _, title in rows:
        cid_str = str(cid or "").strip()
        if not cid_str:
            continue
        tp = brain_dir / cid_str / ".system_generated" / "logs" / "transcript.jsonl"
        if not tp.exists():
            continue
        workspaces: set[str] = set()
        try:
            uri_list = json.loads(raw_uris) if isinstance(raw_uris, str) and raw_uris.strip() else []
        except Exception:
            uri_list = []
        if isinstance(uri_list, list):
            for u in uri_list:
                norm = _normalize_fs_path(str(u or ""))
                if norm:
                    workspaces.add(norm)
        out.append(
            {
                "conversation_id": cid_str,
                "workspaces": workspaces,
                "running": str(status or "") == "CASCADE_RUN_STATUS_RUNNING",
                "title": str(title or "").strip(),
            }
        )
    return out


def _match_local_agy_session(
    candidates: list[dict[str, Any]],
    used_ids: set[str],
    *,
    cwd: str,
    is_active: bool,
) -> tuple[str, str]:
    norm_cwd = _normalize_fs_path(cwd)
    if not norm_cwd or not candidates:
        return "", ""

    available = [c for c in candidates if c["conversation_id"] not in used_ids and norm_cwd in c["workspaces"]]
    if not available:
        return "", ""

    for c in available:
        if c["running"] == is_active:
            used_ids.add(c["conversation_id"])
            return c["conversation_id"], c["title"]

    picked = available[0]
    used_ids.add(picked["conversation_id"])
    return picked["conversation_id"], picked["title"]


def list_herdr_agents(
    brain_dir: Path | None = None,
    *,
    include_remote: bool = True,
    bypass_remote_cache: bool = False,
) -> list[dict[str, Any]]:
    """List all live agent panes inside local and enabled remote Herdr machines."""
    try:
        out = _fetch_herdr_scope_panes(machine="", tab_order_base=0, brain_dir=brain_dir)
    except Exception:
        out = []

    if include_remote and brain_dir is None:
        now = time.monotonic()
        for m_idx, machine in enumerate(list_enabled_herdr_machines(bypass_cache=bypass_remote_cache)):
            cached = _REMOTE_PANES_CACHE.get(machine)
            if not bypass_remote_cache and cached and (now - cached[0]) <= REMOTE_CACHE_TTL_SEC:
                out.extend(cached[1])
                continue
            try:
                remote_items = _fetch_herdr_scope_panes(
                    machine=machine,
                    tab_order_base=1000 + m_idx * 100,
                    bypass_remote_cache=bypass_remote_cache,
                )
                _REMOTE_PANES_CACHE[machine] = (now, remote_items)
                out.extend(remote_items)
            except Exception:
                if cached:
                    out.extend(cached[1])

    out.sort(key=lambda item: (item["tab_order"], item["pane_order"]))
    return out


def find_herdr_pane_by_id(pane_id: str, *, bypass_remote_cache: bool = False) -> dict[str, Any] | None:
    for item in list_herdr_agents(bypass_remote_cache=bypass_remote_cache):
        if item.get("pane_id") == pane_id:
            return item
    return None


def find_herdr_agent(match_text: str) -> dict[str, Any] | None:
    """Find an active Herdr agent pane matching `match_text` (e.g. `[my-agent]`)."""
    if not match_text:
        return None
    needle = match_text.lower()
    for item in list_herdr_agents():
        if needle in (item.get("title") or "").lower():
            return item
    return None


def read_herdr_pane(pane_id: str, max_lines: int = 120) -> dict[str, Any]:
    """Read terminal output of a Herdr pane via `herdr pane read` (local or remote)."""
    machine, raw_id = parse_herdr_pane_id(pane_id)
    cmd_tail = ["pane", "read", "--lines", str(max_lines), raw_id] if max_lines > 0 else ["pane", "read", raw_id]
    try:
        proc = subprocess.run(
            [HERDR_BIN, *_herdr_cmd_args(machine, cmd_tail)],
            capture_output=True,
            text=True,
            env=_herdr_env(),
            timeout=6,
        )
        if proc.returncode != 0:
            return {"ok": False, "pane_id": pane_id, "error": proc.stderr.strip() or proc.stdout.strip()}
        raw = ANSI_RE.sub("", proc.stdout)
        lines = raw.splitlines()
        if max_lines > 0 and len(lines) > max_lines:
            lines = lines[-max_lines:]
        return {"ok": True, "pane_id": pane_id, "text": "\n".join(lines)}
    except Exception as exc:
        return {"ok": False, "pane_id": pane_id, "error": str(exc)}


def send_herdr_keys(pane_id: str, keys: list[str]) -> dict[str, Any]:
    """Send whitelisted key presses to a Herdr pane (local or remote)."""
    cleaned = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
    if not cleaned:
        return {"ok": False, "error": "전송할 키가 없습니다."}
    invalid = [k for k in cleaned if k not in ALLOWED_HERDR_KEYS]
    if invalid:
        return {"ok": False, "error": f"허용되지 않은 키입니다: {', '.join(invalid)}"}
    machine, raw_id = parse_herdr_pane_id(pane_id)
    mapped = ["space" if k == "Space" else k for k in cleaned]
    try:
        proc = subprocess.run(
            [HERDR_BIN, *_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, *mapped])],
            capture_output=True,
            text=True,
            env=_herdr_env(),
            timeout=6,
        )
        if proc.returncode != 0 and mapped == ["space"]:
            proc = subprocess.run(
                [HERDR_BIN, *_herdr_cmd_args(machine, ["pane", "send-text", raw_id, " "])],
                capture_output=True,
                text=True,
                env=_herdr_env(),
                timeout=6,
            )
        if proc.returncode != 0:
            return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip()}
        if any(k in {"Enter", "Escape"} for k in cleaned):
            invalidate_pane_model_cache(pane_id)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
        return {"ok": True, "pane_id": pane_id, "keys": cleaned}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def send_herdr_text(pane_id: str, text: str, *, submit: bool = False) -> dict[str, Any]:
    """Send literal text (and optionally Enter) directly to a Herdr pane (local or remote)."""
    raw_text = str(text if text is not None else "").replace("\r\n", "\n").replace("\x00", "")
    if len(raw_text) > 4000:
        return {"ok": False, "error": "입력 텍스트가 너무 깁니다(최대 4000자)."}
    if not raw_text and not submit:
        return {"ok": False, "error": "전송할 텍스트가 없습니다."}
    machine, raw_id = parse_herdr_pane_id(pane_id)
    try:
        if raw_text:
            proc = subprocess.run(
                [HERDR_BIN, *_herdr_cmd_args(machine, ["pane", "send-text", raw_id, raw_text])],
                capture_output=True,
                text=True,
                env=_herdr_env(),
                timeout=8,
            )
            if proc.returncode != 0:
                return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip() or "텍스트 전송 실패"}
            if submit:
                time.sleep(0.12)
        if submit:
            proc_ent = subprocess.run(
                [HERDR_BIN, *_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"])],
                capture_output=True,
                text=True,
                env=_herdr_env(),
                timeout=6,
            )
            if proc_ent.returncode != 0:
                return {"ok": False, "error": proc_ent.stderr.strip() or proc_ent.stdout.strip() or "Enter 전송 실패"}
            invalidate_pane_model_cache(pane_id)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
        return {"ok": True, "pane_id": pane_id, "text": raw_text, "submit": bool(submit)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def mark_herdr_pane_interrupted(pane_id: str) -> None:
    """Record manual user interrupt timestamp for a Herdr pane."""
    if pane_id:
        _MANUAL_INTERRUPT_TS[pane_id] = time.monotonic()


def interrupt_herdr_pane(pane_id: str) -> dict[str, Any]:
    """Send a single safe interrupt key (`Escape` or `Ctrl+c`) only when pane is working."""
    pane = find_herdr_pane_by_id(pane_id, bypass_remote_cache=True)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    mark_herdr_pane_interrupted(pane_id)
    if pane.get("agent_status") != "working":
        return {"ok": True, "pane_id": pane_id, "sent_key": "", "already_idle": True}
    key = "Escape" if pane.get("agent") == "agy" else "Ctrl+c"
    res = send_herdr_keys(pane_id, [key])
    if not res.get("ok"):
        return res
    return {"ok": True, "pane_id": pane_id, "sent_key": key, "already_idle": False}


_SWITCH_MEMO_FILE = Path(__file__).resolve().parent.parent / "data" / "switch_sessions.json"


def _load_switch_memo() -> dict[str, str]:
    try:
        d = json.loads(_SWITCH_MEMO_FILE.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except Exception:
        return {}


_SWITCH_SESSION_MEMO: dict[str, str] = _load_switch_memo()
_ACCOUNT_PREFIX_RE = re.compile(r"^[a-z0-9_.-]{2,40}$")


def load_local_agy_token_json(prefix: str, *, accounts_dir: Path | None = None) -> tuple[str, str]:
    """Decode `<prefix>.token` (`go-keyring-base64:...` or JSON) into `(canonical_json, email)`."""
    clean = str(prefix or "").strip().lower().split("@")[0]
    if not _ACCOUNT_PREFIX_RE.match(clean):
        raise ValueError("올바르지 않은 계정 이름입니다.")
    token_path = (accounts_dir or ACCOUNTS_DIR) / f"{clean}.token"
    if not token_path.exists():
        raise ValueError(f"`{clean}.token` 파일을 찾지 못했습니다.")
    try:
        raw = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"토큰 파일 읽기 실패: {exc}") from exc
    if raw.startswith("go-keyring-base64:"):
        b64_part = raw.split("go-keyring-base64:", 1)[1].strip()
        try:
            decoded = base64.b64decode(b64_part).decode("utf-8")
        except Exception as exc:
            raise ValueError(f"토큰 base64 디코딩 실패: {exc}") from exc
    else:
        decoded = raw
    try:
        data = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise ValueError(f"토큰 JSON 파싱 실패: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("토큰 JSON 최상위 객체가 올바르지 않습니다.")
    tok = data.get("token")
    if not isinstance(tok, dict) or not (tok.get("refresh_token") or tok.get("access_token")):
        raise ValueError("토큰 JSON에 OAuth 인증 정보가 없습니다.")
    email = str(data.get("id_token_email") or "").strip().lower()
    canonical = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return canonical, email


def push_remote_agy_token(
    machine: str,
    prefix: str,
    *,
    accounts_dir: Path | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """Push decoded OAuth token to remote `~/.gemini/antigravity-cli/antigravity-oauth-token` via stdin (0600)."""
    if not machine:
        return False, "원격 머신 이름이 비어 있습니다."
    try:
        canonical_json, email = load_local_agy_token_json(prefix, accounts_dir=accounts_dir)
    except ValueError as exc:
        return False, str(exc)

    writer_py = (
        "import json,os,pathlib,sys\n"
        "raw=sys.stdin.read()\n"
        "d=json.loads(raw)\n"
        "if not isinstance(d,dict) or not isinstance(d.get('token'),dict):\n"
        "  raise ValueError('invalid token payload')\n"
        "dst_dir=pathlib.Path.home()/'.gemini'/'antigravity-cli'\n"
        "dst_dir.mkdir(parents=True,exist_ok=True)\n"
        "tmp=dst_dir/f'.antigravity-oauth-token.tmp.{os.getpid()}'\n"
        "target=dst_dir/'antigravity-oauth-token'\n"
        "fd=os.open(str(tmp),os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)\n"
        "try:\n"
        "  os.write(fd,raw.encode('utf-8'))\n"
        "  os.fsync(fd)\n"
        "finally:\n"
        "  os.close(fd)\n"
        "os.chmod(str(tmp),0o600)\n"
        "os.replace(str(tmp),str(target))"
    )
    remote_cmd = f"python3 -c {shlex.quote(writer_py)}"
    try:
        proc = subprocess.run(
            ["ssh", *_ssh_base_args(5), machine, remote_cmd],
            input=canonical_json,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        return False, str(exc)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"ssh exit {proc.returncode}").strip()
        return False, err
    return True, email


_NEON_ORCH_SETTINGS = json.dumps(
    {"orchestrator": {"planner": "Gemini 4 Neon (High)", "executor": "Gemini 4 Hydrogen (High)"}},
    ensure_ascii=False,
    separators=(",", ":"),
)


def _account_has_neon(prefix: str) -> bool:
    try:
        from .cockpit_service import load_cockpit_state

        for acc in load_cockpit_state().get("accounts") or []:
            if str(acc.get("email") or "").split("@")[0].lower() == prefix:
                return any("neon" in str(m.get("name") or "") for m in acc.get("models") or [])
    except Exception:
        pass
    return False


def _model_flags_for_account(prefix: str) -> str:
    """Neon accounts default to Orchestrator: planner Neon High / executor Hydrogen High; others use Hydrogen xhigh."""
    if _account_has_neon(prefix):
        return f"--settings {shlex.quote(_NEON_ORCH_SETTINGS)}"
    return "--model gemini-4-hydrogen-xhigh"


async def _select_orchestrator_model(machine: str, raw_id: str) -> bool:
    """Open `/model`, move to the `Orchestrator` row and confirm (planner/executor come from settings)."""

    async def _screen() -> str:
        _, out, _ = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "read", raw_id, "--lines", "30"]))
        return out or ""

    for _ in range(20):
        if "? for shortcuts" in await _screen():
            break
        await asyncio.sleep(1.0)
    else:
        return False
    await asyncio.sleep(0.8)
    await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, "/model"]))
    await asyncio.sleep(0.2)
    await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
    await asyncio.sleep(1.5)
    for _ in range(8):
        scr = await _screen()
        if re.search(r"^>\s*Orchestrator", scr, re.M):
            await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
            await asyncio.sleep(1.5)
            return "Orchestrator ·" in await _screen()
        await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Down"]))
        await asyncio.sleep(0.5)
    await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Escape"]))
    return False


async def switch_herdr_pane_account(
    pane_id: str,
    account: str,
    *,
    exit_timeout: float = 12.0,
    boot_timeout: float = 40.0,
) -> dict[str, Any]:
    """Swap the Google account of an idle local or remote `agy` pane, keeping its conversation.

    Flow (local): Ctrl+c x2 -> `agy -s <prefix> --conversation <id>`.
    Flow (remote): pre-validate local `.token` -> Ctrl+c x2 -> push decoded JSON via stdin (`0600`) -> `agy --conversation <id>`.
    """
    prefix = str(account or "").strip().lower().split("@")[0]
    if not _ACCOUNT_PREFIX_RE.match(prefix):
        return {"ok": False, "error": "올바르지 않은 계정 이름입니다."}
    pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id, bypass_remote_cache=True)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    machine, raw_id = parse_herdr_pane_id(pane_id)
    if pane.get("agent") != "agy":
        return {"ok": False, "error": "agy 터미널에서만 계정을 전환할 수 있습니다."}
    if pane.get("agent_status") in {"working", "blocked", "needs_input"}:
        return {"ok": False, "error": "작업 중이거나 입력 대기 중입니다. 끝나거나 중단한 뒤 다시 시도하세요."}
    session_id = str(pane.get("session_id") or "")
    if not re.match(r"^[0-9a-f-]{36}$", session_id):
        session_id = _SWITCH_SESSION_MEMO.get(pane_id, "") or _PANE_MAIN_SESSION_CACHE.get(pane_id, "")
    if not re.match(r"^[0-9a-f-]{36}$", session_id):
        return {"ok": False, "error": "이어갈 대화 ID를 확인하지 못했습니다. 메시지를 한 번 보낸 뒤 다시 시도하세요."}
    if machine:
        try:
            load_local_agy_token_json(prefix)
        except ValueError as exc:
            return {"ok": False, "error": f"로컬 토큰 확인 실패: {exc}"}

    _SWITCH_SESSION_MEMO[pane_id] = session_id
    try:
        _SWITCH_MEMO_FILE.write_text(json.dumps(_SWITCH_SESSION_MEMO), encoding="utf-8")
    except Exception:
        pass

    eff_boot_timeout = max(boot_timeout, 45.0) if machine else boot_timeout
    async with AsyncExitStack() as stack:
        if machine:
            await stack.enter_async_context(_pane_lock(f"__machine_switch__:{machine}"))
        await stack.enter_async_context(_pane_lock(pane_id))
        for _ in range(2):
            await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Ctrl+c"]))
            await asyncio.sleep(0.6)
        deadline = time.monotonic() + exit_timeout
        left = False
        while time.monotonic() < deadline:
            await asyncio.sleep(0.8)
            cur = await asyncio.to_thread(find_herdr_pane_by_id, pane_id, bypass_remote_cache=True)
            if cur and cur.get("agent") != "agy":
                left = True
                break
        if not left:
            return {"ok": False, "error": "agy 종료를 확인하지 못해 전환을 중단했습니다(대화는 그대로)."}
        await asyncio.sleep(0.5)
        if machine:
            ok_push, push_info = await asyncio.to_thread(push_remote_agy_token, machine, prefix)
            if not ok_push:
                return {"ok": False, "error": f"원격 토큰 전송 실패: {push_info}"}
            cmd = f"agy --conversation {session_id} {_model_flags_for_account(prefix)}"
        else:
            cmd = f"agy -s {prefix} --conversation {session_id} {_model_flags_for_account(prefix)}"
        rc1, _, err1 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, cmd]))
        if rc1 != 0:
            return {"ok": False, "error": err1 or "재실행 명령 입력 실패"}
        await asyncio.sleep(0.15)
        await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))

        deadline = time.monotonic() + eff_boot_timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            cur = await asyncio.to_thread(find_herdr_pane_by_id, pane_id, bypass_remote_cache=True)
            if cur and cur.get("agent") == "agy":
                invalidate_pane_model_cache(pane_id)
                if machine:
                    _REMOTE_PANES_CACHE.pop(machine, None)
                    _REMOTE_ACCOUNT_CACHE.pop(machine, None)
                orchestrator = None
                if _account_has_neon(prefix):
                    orchestrator = await _select_orchestrator_model(machine, raw_id)
                return {
                    "ok": True,
                    "pane_id": pane_id,
                    "account": prefix,
                    "session_id": session_id,
                    "orchestrator": orchestrator,
                }
    return {"ok": False, "error": "새 계정으로 agy 재시작을 확인하지 못했습니다. 터미널을 확인하세요."}


async def answer_herdr_question(
    pane_id: str,
    answers: list[dict[str, Any]],
    *,
    questions: list[dict[str, Any]] | None = None,
    brain_dir: Path | None = None,
) -> dict[str, Any]:
    """Answer an open `ask_question` TUI prompt on a Herdr `agy` pane without acquiring `_pane_lock`."""
    pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    if pane.get("agent") != "agy":
        return {"ok": False, "error": "질문 응답은 agy 터미널에서만 지원됩니다."}

    machine, raw_id = parse_herdr_pane_id(pane_id)
    session_id = pane.get("session_id", "")
    active_q = questions
    if not active_q and session_id:
        pending = await asyncio.to_thread(
            detect_pending_ask_question,
            session_id,
            brain_dir=brain_dir,
            machine=machine,
        )
        active_q = (pending or {}).get("questions") or []
    if not active_q or len(answers) != len(active_q):
        return {"ok": False, "error": "응답할 질문 개수와 선택 내용이 일치하지 않습니다."}

    async def _send_key(key: str) -> tuple[int, str]:
        k = "space" if key == "Space" else key
        rc, _, err = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, k]))
        if rc != 0 and k == "space":
            rc, _, err = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, " "]))
        return rc, err

    for q, ans in zip(active_q, answers):
        opts = q.get("options") or []
        is_multi = bool(q.get("is_multi_select", False))
        raw_sel = ans.get("selected_indices") or []
        sel = sorted({int(i) for i in raw_sel if isinstance(i, (int, float, str)) and str(i).isdigit() and 0 <= int(i) < len(opts)})
        other_text = str(ans.get("other_text") or "").strip()

        if is_multi:
            cur = 0
            for idx in sel:
                for _ in range(idx - cur):
                    rc, err = await _send_key("Down")
                    if rc != 0:
                        return {"ok": False, "error": err or "방향키 전송 실패"}
                    await asyncio.sleep(0.06)
                rc, err = await _send_key("space")
                if rc != 0:
                    return {"ok": False, "error": err or "Space 선택 실패"}
                await asyncio.sleep(0.08)
                cur = idx

            if other_text:
                for _ in range(max(0, len(opts) - cur)):
                    rc, err = await _send_key("Down")
                    if rc != 0:
                        return {"ok": False, "error": err or "방향키 전송 실패"}
                    await asyncio.sleep(0.06)
                await _send_key("Enter")
                await asyncio.sleep(0.15)
                rc_t, _, err_t = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, other_text]))
                if rc_t != 0:
                    return {"ok": False, "error": err_t or "직접 입력 텍스트 전송 실패"}
                await asyncio.sleep(0.12)
                await _send_key("Enter")
            else:
                await _send_key("Enter")
        else:
            if other_text:
                for _ in range(len(opts)):
                    rc, err = await _send_key("Down")
                    if rc != 0:
                        return {"ok": False, "error": err or "방향키 전송 실패"}
                    await asyncio.sleep(0.06)
                await _send_key("Enter")
                await asyncio.sleep(0.15)
                rc_t, _, err_t = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, other_text]))
                if rc_t != 0:
                    return {"ok": False, "error": err_t or "직접 입력 텍스트 전송 실패"}
                await asyncio.sleep(0.12)
                await _send_key("Enter")
            elif sel:
                for _ in range(sel[0]):
                    rc, err = await _send_key("Down")
                    if rc != 0:
                        return {"ok": False, "error": err or "방향키 전송 실패"}
                    await asyncio.sleep(0.06)
                await _send_key("Enter")

        await asyncio.sleep(0.25)

    await asyncio.sleep(0.35)
    scr = await asyncio.to_thread(read_herdr_pane, pane_id, 35)
    screen_text = scr.get("text", "") if scr.get("ok") else ""
    low_scr = screen_text.lower()
    if any(tok in low_scr for tok in ("submit answers", "press enter to submit", "confirm and submit")):
        await _send_key("Enter")
        await asyncio.sleep(0.35)
        scr = await asyncio.to_thread(read_herdr_pane, pane_id, 35)
        screen_text = scr.get("text", "") if scr.get("ok") else ""

    still_pending = (
        await asyncio.to_thread(detect_pending_ask_question, session_id, brain_dir=brain_dir, machine=machine)
        if session_id
        else None
    )
    return {
        "ok": True,
        "pane_id": pane_id,
        "still_pending": bool(still_pending),
        "pending_question": still_pending,
        "screen_text": screen_text,
    }


async def answer_herdr_approval(
    pane_id: str,
    selected_index: int,
    *,
    default_index: int = 0,
) -> dict[str, Any]:
    """Answer an interactive terminal approval prompt (`Yes/No` selector) without acquiring `_pane_lock`."""
    pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    if pane.get("agent") != "agy":
        return {"ok": False, "error": "실행 승인은 agy 터미널에서만 지원됩니다."}

    machine, raw_id = parse_herdr_pane_id(pane_id)
    live_prompt = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
    before_id = (live_prompt or {}).get("prompt_id", "")
    cur_idx = int(live_prompt["default_index"]) if live_prompt and "default_index" in live_prompt else int(default_index)

    opts = (live_prompt or {}).get("questions", [{}])[0].get("options") or []
    target_idx = int(selected_index)
    if target_idx < 0 or (opts and target_idx >= len(opts)):
        return {"ok": False, "error": f"선택 번호가 범위를 벗어났습니다: {target_idx}"}

    delta = target_idx - cur_idx
    if delta != 0:
        move_key = "Down" if delta > 0 else "Up"
        for _ in range(abs(delta)):
            rc, _, err = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, move_key]))
            if rc != 0:
                return {"ok": False, "error": err or "방향키 전송 실패"}
            await asyncio.sleep(0.06)

    rc_e, _, err_e = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
    if rc_e != 0:
        return {"ok": False, "error": err_e or "Enter 전송 실패"}

    await asyncio.sleep(0.35)
    if machine:
        _REMOTE_PANES_CACHE.pop(machine, None)
    after_prompt = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
    still_pending = bool(after_prompt and before_id and after_prompt.get("prompt_id") == before_id)
    return {
        "ok": True,
        "pane_id": pane_id,
        "selected_index": target_idx,
        "still_pending": still_pending,
        "pending_question": after_prompt,
    }


def _is_tui_chrome_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if set(s) <= {"─", "-", "━", "="}:
        return True
    prefixes = (
        "❯",
        ">",
        "…/",
        "(😺 OmO",
        "? for shortcuts",
        "accept-edits ·",
    )
    return any(s.startswith(p) for p in prefixes) or "TPS " in s and "Cache hit" in s


def extract_omo_reply(before_screen: str, after_screen: str, sent_prompt: str) -> str:
    """Extract clean assistant reply from OmO/TUI pane screen diff."""
    after_clean = ANSI_RE.sub("", after_screen)
    lines = after_clean.splitlines()

    anchor = " ".join(sent_prompt.split())[:32].strip()
    start_idx = -1
    if anchor:
        for i in range(len(lines) - 1, -1, -1):
            if anchor in lines[i]:
                start_idx = i + 1
                break

    if start_idx >= 0:
        candidate_lines = lines[start_idx:]
    else:
        before_set = set(ANSI_RE.sub("", before_screen).splitlines())
        candidate_lines = [ln for ln in lines if ln not in before_set]

    # Strip bottom prompt/status chrome
    while candidate_lines and (_is_tui_chrome_line(candidate_lines[-1]) or not candidate_lines[-1].strip()):
        candidate_lines.pop()

    filtered = [ln for ln in candidate_lines if not _is_tui_chrome_line(ln)]
    return "\n".join(filtered).strip()


def extract_slash_output(before_screen: str, after_screen: str, command: str) -> str:
    """Extract newly rendered TUI output from a slash command screen snapshot."""
    before_clean = ANSI_RE.sub("", before_screen or "")
    after_clean = ANSI_RE.sub("", after_screen or "")
    before_set = {ln.rstrip() for ln in before_clean.splitlines()}
    after_lines = after_clean.splitlines()

    diff_lines = [
        ln
        for ln in after_lines
        if ln.rstrip() not in before_set and not _is_tui_chrome_line(ln)
    ]
    cmd = (command or "").strip().lower()
    if diff_lines:
        if cmd and diff_lines[0].strip().lower() == cmd:
            diff_lines = diff_lines[1:]
        while diff_lines and not diff_lines[0].strip():
            diff_lines.pop(0)
        while diff_lines and not diff_lines[-1].strip():
            diff_lines.pop()
        if diff_lines:
            return "\n".join(diff_lines).strip()

    if cmd:
        for i in range(len(after_lines) - 1, -1, -1):
            if cmd in after_lines[i].lower():
                tail = [ln for ln in after_lines[i + 1 :] if not _is_tui_chrome_line(ln)]
                if any(ln.strip() for ln in tail):
                    return "\n".join(tail).strip()
                break

    fallback = [ln for ln in after_lines[-20:] if not _is_tui_chrome_line(ln)]
    return "\n".join(fallback).strip()


_COMPACT_STEPS_RE = re.compile(r"(\d+\s+steps?\s+summarized)", re.IGNORECASE)
_COMPACT_TOKENS_RE = re.compile(r"(compacted\s+from\s+[\d,]+\s+tokens)", re.IGNORECASE)


def extract_compact_summary(after_screen: str, diff_out: str = "") -> str:
    """Summarize `/compact` result from newly diffed TUI lines or trailing screen lines."""
    diff_clean = ANSI_RE.sub("", diff_out or "").strip()
    after_clean = ANSI_RE.sub("", after_screen or "").strip()

    for blob in (diff_clean, "\n".join(after_clean.splitlines()[-25:])):
        if not blob:
            continue
        for pat in (_COMPACT_STEPS_RE, _COMPACT_TOKENS_RE):
            matches = pat.findall(blob)
            if matches:
                return f"✅ 대화를 압축(컴팩트)했습니다. ({matches[-1]})"

    diff_low = diff_clean.lower()
    if any(
        tok in diff_low
        for tok in (
            "nothing to compact",
            "no conversation",
            "compaction cancelled",
            "compaction failed",
            "failed",
            "error",
        )
    ):
        snippet = " ".join(diff_clean.splitlines()).strip()
        if len(snippet) > 180:
            snippet = snippet[:180] + "…"
        return f"ℹ️ 컴팩트 안내: {snippet}"

    return "✅ 대화를 압축(컴팩트)했습니다."


_EFFORT_AVAILABLE_RE = re.compile(
    r"Reasoning\s+effort:\s*(?P<current>[A-Za-z0-9_-]+)\.\s*Available:\s*(?P<levels>[A-Za-z0-9_,\s-]+?)(?:\.|$)",
    re.IGNORECASE,
)
_EFFORT_UNSUPPORTED_RE = re.compile(
    r'Reasoning\s+effort\s+"(?P<bad>[^"]+)"\s+is\s+not\s+supported\s+by\s+(?P<model>\S+?)\.\s*Available:\s*(?P<levels>[A-Za-z0-9_,\s-]+?)(?:\.|$)',
    re.IGNORECASE,
)
_EFFORT_NO_REASONING_RE = re.compile(
    r"(?:Error:\s*)?Model\s+(?P<model>\S+)\s+does\s+not\s+support\s+reasoning\.?",
    re.IGNORECASE,
)
_EFFORT_ON_OFF_RE = re.compile(
    r"(?:Error:\s*)?Reasoning\s+effort\s+is\s+not\s+configurable\s+for\s+(?P<model>[^;]+);\s*this\s+model\s+supports\s+on/off\s+only\.[^.\n]*(?:\.\s*Use\s+/reasoning\s+on\s+or\s+/reasoning\s+off\.?)?",
    re.IGNORECASE,
)
_EFFORT_NO_MODEL_RE = re.compile(r"(?:Error:\s*)?No\s+model\s+is\s+active\.?", re.IGNORECASE)


def _join_non_chrome_lines(text: str) -> str:
    clean = ANSI_RE.sub("", text or "")
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip() and not _is_tui_chrome_line(ln)]
    return " ".join(" ".join(lines).split())


def parse_efforts_output(diff_out: str, after_screen: str = "") -> dict[str, Any]:
    """Parse `/efforts` TUI notification text into structured capability and effort choices."""
    diff_blob = _join_non_chrome_lines(diff_out)
    tail_lines = ANSI_RE.sub("", after_screen or "").splitlines()[-14:]
    tail_blob = _join_non_chrome_lines("\n".join(tail_lines))

    for blob in (diff_blob, tail_blob):
        if not blob:
            continue
        candidates: list[tuple[int, str, re.Match[str]]] = []
        for kind, pat in (
            ("unsupported_level", _EFFORT_UNSUPPORTED_RE),
            ("none", _EFFORT_NO_REASONING_RE),
            ("on_off", _EFFORT_ON_OFF_RE),
            ("no_model", _EFFORT_NO_MODEL_RE),
            ("graded", _EFFORT_AVAILABLE_RE),
        ):
            for m in pat.finditer(blob):
                candidates.append((m.end(), kind, m))
        if not candidates:
            continue
        _, kind, m = max(candidates, key=lambda item: item[0])
        if kind == "unsupported_level":
            levels = [lv.strip().lower() for lv in m.group("levels").split(",") if lv.strip()]
            return {
                "kind": "unsupported_level",
                "current_effort": "",
                "available_efforts": levels,
                "message": m.group(0).strip(),
            }
        if kind in {"none", "on_off", "no_model"}:
            return {
                "kind": kind,
                "current_effort": "",
                "available_efforts": [],
                "message": f"ℹ️ {m.group(0).strip()}",
            }
        cur = m.group("current").strip().lower()
        levels = [lv.strip().lower() for lv in m.group("levels").split(",") if lv.strip()]
        return {
            "kind": "graded",
            "current_effort": cur,
            "available_efforts": levels,
            "message": m.group(0).strip(),
        }

    return {
        "kind": "unknown",
        "current_effort": "",
        "available_efforts": [],
        "message": (diff_out or "").strip(),
    }


_INTERRUPT_LINE_RE = re.compile(
    r"(?:interrupted\s*·\s*what should|⎿\s*interrupted\b|^\s*interrupted\s*$|request\s+cancelled|operation\s+canceled|generation\s+stopped|\^c\s*$)",
    re.IGNORECASE | re.MULTILINE,
)


def detect_turn_interrupted_on_screen(
    before_screen: str,
    after_screen: str,
    sent_prompt: str = "",
) -> bool:
    """Detect whether the current turn was interrupted (`Esc` / `Ctrl+c`) on screen."""
    before_clean = ANSI_RE.sub("", before_screen or "")
    after_clean = ANSI_RE.sub("", after_screen or "")
    if not after_clean.strip():
        return False

    before_matches = len(_INTERRUPT_LINE_RE.findall(before_clean))
    after_matches = len(_INTERRUPT_LINE_RE.findall(after_clean))
    if after_matches > before_matches:
        return True

    prompt_prefix = " ".join((sent_prompt or "").split())[:24].strip()
    if prompt_prefix:
        tail_lines = after_clean.splitlines()[-45:]
        for idx in range(len(tail_lines) - 1, -1, -1):
            if prompt_prefix in " ".join(tail_lines[idx].split()):
                after_prompt_blob = "\n".join(tail_lines[idx + 1 :])
                if _INTERRUPT_LINE_RE.search(after_prompt_blob):
                    return True
                break

    return False


_SHELL_PROMPT_LINE_RE = re.compile(
    r"^\s*(?:[\w.\-]+@[\w.\-]+(?:\s+[^\n%$#>]*|\:[^\n$#>]*)?\s*[%$#>]|[^\s]{0,30}\s*[%$#>])\s*$"
)


def extract_shell_output(before_screen: str, after_screen: str, sent_cmd: str) -> str:
    """Extract clean shell command output between the sent command and trailing prompt."""
    before_lines = [ln.rstrip() for ln in ANSI_RE.sub("", before_screen or "").splitlines()]
    after_lines = [ln.rstrip() for ln in ANSI_RE.sub("", after_screen or "").splitlines()]
    cmd_clean = " ".join((sent_cmd or "").split()).strip()

    candidate: list[str] = []
    if cmd_clean:
        for i in range(len(after_lines) - 1, -1, -1):
            if cmd_clean in " ".join(after_lines[i].split()):
                candidate = after_lines[i + 1 :]
                break

    if not candidate and after_lines:
        prefix = 0
        limit = min(len(before_lines), len(after_lines))
        while prefix < limit and before_lines[prefix] == after_lines[prefix]:
            prefix += 1
        candidate = after_lines[prefix:]

    while candidate and not candidate[0].strip():
        candidate.pop(0)
    while candidate and (not candidate[-1].strip() or _SHELL_PROMPT_LINE_RE.match(candidate[-1])):
        candidate.pop()
    while candidate and not candidate[-1].strip():
        candidate.pop()

    return "\n".join(candidate).strip()


_EFFORT_REJECT_RE = re.compile(
    r"(?:isn['’]t\s+adjustable|not\s+adjustable|not\s+supported|unsupported|cannot|invalid|error)",
    re.I,
)


def _inspect_agy_effort_result(screen_text: str, target_level: str) -> tuple[bool, str, str, str]:
    """Parse `agy` `/effort` terminal response and footer to verify actual change or rejection."""
    clean = ANSI_RE.sub("", screen_text or "")
    lines = [ln.rstrip() for ln in clean.splitlines() if ln.strip()]

    last_cmd_idx = -1
    for i, ln in enumerate(lines):
        if re.match(r"^\s*[>❯]\s*/effort\b", ln):
            last_cmd_idx = i

    if last_cmd_idx >= 0:
        tail = lines[last_cmd_idx + 1 :]
        resp_lines: list[str] = []
        for ln in tail:
            if re.match(r"^\s*[─═-]{6,}\s*$", ln):
                break
            resp_lines.append(ln)
    else:
        non_div = [ln for ln in lines if not re.match(r"^\s*[─═-]{6,}\s*$", ln)]
        resp_lines = non_div[-8:]

    resp_block = "\n".join(resp_lines)
    new_model = extract_pane_model_from_screen(screen_text, agent_kind="agy")
    applied = extract_pane_effort(new_model)

    if resp_block and _EFFORT_REJECT_RE.search(resp_block):
        reason = ""
        for ln in resp_lines:
            stripped = ln.strip()
            if "⎿" in stripped or _EFFORT_REJECT_RE.search(stripped):
                reason = stripped.lstrip("⎿").strip()
                break
        return False, applied, new_model, f"Effort 변경 불가: {reason or '지원되지 않는 모델입니다.'}"

    confirmed_match = re.search(rf"Effort\s+set\s+to\s+{re.escape(target_level)}\b", resp_block, re.I)
    confirmed = (applied == target_level) or (bool(confirmed_match) and not applied)
    detail = confirmed_match.group(0) if confirmed_match else (f"Effort set to {applied}" if applied else "")
    return confirmed, applied, new_model, detail


async def set_herdr_pane_effort(pane_id: str, level: str) -> dict[str, Any]:
    """Set reasoning effort directly for an idle `agy` (`/effort <lv>`) or `pi` (`/efforts <lv>`) pane."""
    lv = str(level or "").strip().lower()
    pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    agent_kind = str(pane.get("agent") or "").strip()
    if agent_kind == "agy":
        if lv not in AGY_EFFORT_LEVEL_CHOICES:
            return {"ok": False, "error": f"agy에서 지원하지 않는 Effort입니다: {lv} (low, medium, high, xhigh)"}
    elif agent_kind == "pi":
        if lv not in EFFORT_LEVEL_CHOICES:
            return {"ok": False, "error": f"OmO에서 지원하지 않는 Effort입니다: {lv}"}
    else:
        return {"ok": False, "error": "agy 또는 OmO 터미널에서만 Effort를 변경할 수 있습니다."}

    if pane.get("agent_status") == "working":
        return {"ok": False, "error": "에이전트 작업 중에는 Effort를 변경할 수 없습니다."}

    prev_effort = extract_pane_effort(str(pane.get("model") or ""))

    if agent_kind == "pi":
        res = await run_herdr_slash_command(pane_id, f"/efforts {lv}")
        if not res.get("ok"):
            return res
        invalidate_pane_model_cache(pane_id)
        scr_res = await asyncio.to_thread(read_herdr_pane, pane_id, 10)
        screen_txt = scr_res.get("text", "") if scr_res.get("ok") else ""
        new_model = extract_pane_model_from_screen(screen_txt, agent_kind="pi") or str(pane.get("model") or "")
        applied = extract_pane_effort(new_model) or lv
        return {
            "ok": True,
            "pane_id": pane_id,
            "effort": applied,
            "previous_effort": prev_effort,
            "model": new_model,
            "confirmed_text": f"Effort set to {applied}",
        }

    machine, raw_id = parse_herdr_pane_id(pane_id)
    confirmed = False
    applied = ""
    new_model = ""
    detail = ""
    async with _pane_lock(pane_id):
        rc1, _, err1 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, f"/effort {lv}"]))
        if rc1 != 0:
            return {"ok": False, "error": err1 or "/effort 명령 입력 실패"}
        await asyncio.sleep(0.15)
        rc2, _, err2 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
        if rc2 != 0:
            return {"ok": False, "error": err2 or "Enter 키 전송 실패"}
        await asyncio.sleep(0.85)
        scr_res = await asyncio.to_thread(read_herdr_pane, pane_id, 16)
        screen_txt = scr_res.get("text", "") if scr_res.get("ok") else ""
        confirmed, applied, new_model, detail = _inspect_agy_effort_result(screen_txt, lv)
        if not confirmed and not detail.startswith("Effort 변경 불가:"):
            await asyncio.sleep(0.55)
            scr_res2 = await asyncio.to_thread(read_herdr_pane, pane_id, 16)
            screen_txt2 = scr_res2.get("text", "") if scr_res2.get("ok") else ""
            confirmed, applied, new_model, detail = _inspect_agy_effort_result(screen_txt2, lv)

    invalidate_pane_model_cache(pane_id)
    if machine:
        _REMOTE_PANES_CACHE.pop(machine, None)

    if not confirmed:
        return {
            "ok": False,
            "error": detail or f"Effort 변경이 터미널에서 확인되지 않았습니다 (요청: {lv}, 현재: {applied or prev_effort or '알 수 없음'}).",
        }

    return {
        "ok": True,
        "pane_id": pane_id,
        "effort": applied or lv,
        "previous_effort": prev_effort,
        "model": new_model or str(pane.get("model") or ""),
        "confirmed_text": detail,
    }


async def run_herdr_slash_command(
    pane_id: str,
    command: str,
    *,
    wait_sec: float = 0.9,
    compact_timeout: float = 120.0,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    """Run an interactive/query slash command on a Herdr (`agy` or `pi`/OmO) pane."""
    cmd, arg = parse_slash_command(command)
    if not cmd or cmd not in ALLOWED_SLASH_COMMANDS:
        return {"ok": False, "error": f"지원하지 않는 슬래시 명령입니다: {command}"}

    pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
    if not pane:
        return {"ok": False, "error": f"Herdr `{pane_id}` 팬을 찾지 못했습니다."}
    agent_kind = str(pane.get("agent") or "").strip()
    if cmd not in get_allowed_slash_commands(agent_kind):
        return {"ok": False, "error": slash_unsupported_error(agent_kind, command)}
    if cmd == "/efforts" and arg and arg not in EFFORT_LEVEL_CHOICES:
        return {
            "ok": False,
            "error": f"지원하지 않는 effort 값입니다: {arg} (사용 가능: minimal, low, medium, high, xhigh, max)",
        }
    if pane.get("agent_status") == "working":
        return {"ok": False, "error": "현재 에이전트가 작업 중이라 슬래시 명령을 실행할 수 없습니다."}

    full_cmd = f"{cmd} {arg}".strip()
    machine, raw_id = parse_herdr_pane_id(pane_id)
    session_id = str(pane.get("session_id") or "")
    is_agy_transcript = agent_kind == "agy" and bool(session_id)
    async with _pane_lock(pane_id):
        before_max_step = -1
        if cmd == "/compact" and is_agy_transcript:
            before_steps = await asyncio.to_thread(read_transcript_steps, session_id, machine=machine)
            before_max_step = max((int(s.get("step_index", -1)) for s in before_steps), default=-1)

        before_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
        before_screen = before_res.get("text", "") if before_res.get("ok") else ""

        rc1, _, err1 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, full_cmd]))
        if rc1 != 0:
            return {"ok": False, "error": err1 or "슬래시 명령 입력 실패"}
        await asyncio.sleep(0.15)

        rc2, _, err2 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
        if rc2 != 0:
            return {"ok": False, "error": err2 or "Enter 키 전송 실패"}

        if cmd == "/compact":
            started_at = time.monotonic()
            deadline = started_at + float(compact_timeout)
            saw_working = False
            saw_compacting = False
            checkpoint_step = -1
            idle_without_change = 0
            after_screen = before_screen
            diff_out = ""

            while time.monotonic() < deadline:
                await asyncio.sleep(float(poll_interval))
                if machine:
                    _REMOTE_PANES_CACHE.pop(machine, None)
                    _REMOTE_SESSION_CACHE.pop(machine, None)
                cur_pane = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
                is_working = bool(cur_pane and cur_pane.get("agent_status") == "working")
                if is_working:
                    saw_working = True
                    idle_without_change = 0
                if cur_pane and cur_pane.get("session_id"):
                    session_id = str(cur_pane.get("session_id"))

                if is_agy_transcript:
                    new_steps = await asyncio.to_thread(
                        read_transcript_steps,
                        session_id,
                        min_step=before_max_step,
                        machine=machine,
                    )
                    done_ckpts = [
                        int(s.get("step_index", -1))
                        for s in new_steps
                        if s.get("type") == "CHECKPOINT"
                        and str(s.get("status") or "").upper() in {"DONE", ""}
                    ]
                    if done_ckpts:
                        checkpoint_step = max(done_ckpts)
                        latest_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                        if latest_res.get("ok"):
                            after_screen = latest_res.get("text", "")
                        diff_out = extract_slash_output(before_screen, after_screen, cmd)
                        break

                after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                if after_res.get("ok"):
                    after_screen = after_res.get("text", "")
                diff_out = extract_slash_output(before_screen, after_screen, cmd)
                diff_low = diff_out.lower()
                tail_low = "\n".join(ANSI_RE.sub("", after_screen or "").splitlines()[-20:]).lower()
                is_compacting_banner = (
                    "compacting context" in tail_low
                    or "compacting context" in diff_low
                    or "compacting conversation" in diff_low
                )
                if is_compacting_banner:
                    saw_compacting = True
                    idle_without_change = 0

                has_compact_done_marker = any(
                    tok in diff_low
                    for tok in (
                        "conversation compacted",
                        "steps summarized",
                        "compacted from ",
                        "[compaction]",
                        "nothing to compact",
                        "no conversation",
                        "compaction failed",
                        "compaction cancelled",
                    )
                )
                if not is_working and not is_compacting_banner and has_compact_done_marker:
                    break
                if (saw_working or saw_compacting) and not is_working and not is_compacting_banner:
                    idle_without_change += 1
                    if idle_without_change >= 3:
                        break
                elif (
                    not is_working
                    and not is_compacting_banner
                    and (time.monotonic() - started_at) >= 3.0
                    and diff_out
                ):
                    break
                elif (
                    not is_working
                    and not is_compacting_banner
                    and not is_agy_transcript
                    and (time.monotonic() - started_at) >= 12.0
                ):
                    break

            invalidate_pane_model_cache(pane_id)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
                _REMOTE_SESSION_CACHE.pop(machine, None)
            diff_low = diff_out.lower()
            if "compaction failed" in diff_low:
                err_snippet = " ".join(diff_out.splitlines()).strip()
                if len(err_snippet) > 180:
                    err_snippet = err_snippet[:180] + "…"
                return {
                    "ok": False,
                    "pane_id": pane_id,
                    "command": cmd,
                    "error": err_snippet or "대화 압축에 실패했습니다.",
                    "screen_text": after_screen,
                }
            if not machine and session_id:
                mark_pane_compacted(pane_id, session_id)
            return {
                "ok": True,
                "pane_id": pane_id,
                "command": cmd,
                "interactive": False,
                "text": extract_compact_summary(after_screen, diff_out),
                "screen_text": after_screen,
                "conversation_id": session_id,
                "step_index": checkpoint_step,
            }

        if cmd == "/efforts":
            await asyncio.sleep(min(wait_sec, 0.55))
            after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
            after_screen = after_res.get("text", "") if after_res.get("ok") else ""

            # If pi-tui argument autocomplete consumed the 1st Enter, submit once more cleanly.
            if arg:
                clean_tail = [ln.strip() for ln in ANSI_RE.sub("", after_screen).splitlines()[-8:] if ln.strip()]
                if any((ln.startswith("❯") or ln.startswith(">")) and "/efforts" in ln.lower() for ln in clean_tail):
                    await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
                    await asyncio.sleep(0.35)
                    after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                    after_screen = after_res.get("text", "") if after_res.get("ok") else ""

            extracted = extract_slash_output(before_screen, after_screen, full_cmd)
            parsed_eff = parse_efforts_output(extracted, after_screen)
            if parsed_eff.get("kind") == "unknown" and not extracted:
                await asyncio.sleep(0.35)
                after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                after_screen = after_res.get("text", "") if after_res.get("ok") else ""
                extracted = extract_slash_output(before_screen, after_screen, full_cmd)
                parsed_eff = parse_efforts_output(extracted, after_screen)

            if not arg:
                if parsed_eff.get("kind") == "graded" and parsed_eff.get("available_efforts"):
                    return {
                        "ok": True,
                        "pane_id": pane_id,
                        "command": full_cmd,
                        "interactive": True,
                        "picker": "efforts",
                        "model": pane.get("model", ""),
                        "current_effort": parsed_eff["current_effort"],
                        "available_efforts": parsed_eff["available_efforts"],
                        "text": parsed_eff["message"],
                        "screen_text": after_screen,
                    }
                return {
                    "ok": True,
                    "pane_id": pane_id,
                    "command": full_cmd,
                    "interactive": False,
                    "text": parsed_eff.get("message") or extracted or after_screen,
                    "screen_text": after_screen,
                }

            invalidate_pane_model_cache(pane_id)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
                _REMOTE_SESSION_CACHE.pop(machine, None)
            if parsed_eff.get("kind") == "graded":
                msg = (
                    f"✅ 추론 강도(Effort)를 `{parsed_eff['current_effort']}`로 설정했습니다. "
                    f"(선택 가능: {', '.join(parsed_eff['available_efforts'])})"
                )
            else:
                msg = parsed_eff.get("message") or extracted or f"Effort 명령({full_cmd})을 실행했습니다."
            return {
                "ok": True,
                "pane_id": pane_id,
                "command": full_cmd,
                "interactive": False,
                "current_effort": parsed_eff.get("current_effort", ""),
                "available_efforts": parsed_eff.get("available_efforts", []),
                "text": msg,
                "screen_text": after_screen,
            }

        await asyncio.sleep(wait_sec)
        after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
        after_screen = after_res.get("text", "") if after_res.get("ok") else ""
        extracted = extract_slash_output(before_screen, after_screen, cmd)

        if cmd == "/usage":
            for _ in range(3):
                low = extracted.lower()
                if extracted and "loading" not in low and "fetching" not in low:
                    break
                await asyncio.sleep(0.5)
                after_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                after_screen = after_res.get("text", "") if after_res.get("ok") else ""
                extracted = extract_slash_output(before_screen, after_screen, cmd)

            if "CLAUDE AND GPT MODELS" not in extracted and ("pgdn" in extracted.lower() or "of " in extracted.lower()):
                await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "End"]))
                await asyncio.sleep(0.35)
                page2_res = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                page2_screen = page2_res.get("text", "") if page2_res.get("ok") else ""
                page2_ext = extract_slash_output(before_screen, page2_screen, cmd)
                if page2_ext:
                    extracted = f"{extracted}\n{page2_ext}"

            await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Escape"]))
            return {
                "ok": True,
                "pane_id": pane_id,
                "command": cmd,
                "interactive": False,
                "text": extracted or after_screen,
                "screen_text": after_screen,
            }

        if cmd in {"/new", "/clear"}:
            invalidate_pane_model_cache(pane_id)
            mark_pane_new_conversation(pane_id, session_id)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
                _REMOTE_SESSION_CACHE.pop(machine, None)
            msg = "✅ 새 대화를 시작했습니다." if cmd == "/new" else "✅ 화면을 비웠습니다."
            return {
                "ok": True,
                "pane_id": pane_id,
                "command": cmd,
                "interactive": False,
                "text": msg,
                "screen_text": after_screen,
            }

        invalidate_pane_model_cache(pane_id)
        # For `/model`, keep the TUI selector open so LIVE terminal dialog can drive Up/Down/Enter.
        return {
            "ok": True,
            "pane_id": pane_id,
            "command": cmd,
            "interactive": True,
            "text": extracted or after_screen,
            "screen_text": after_screen,
        }


async def _run_herdr_cmd(args: list[str], timeout: int = 10) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        HERDR_BIN,
        *args,
        env=_herdr_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    return proc.returncode or 0, out.decode("utf-8", "replace").strip(), err.decode("utf-8", "replace").strip()


def _pane_terminal_status(pane: dict[str, Any] | None) -> str:
    """Return actual terminal status, falling back to agent_status for test mocks."""
    if not pane:
        return ""
    return str(pane.get("raw_agent_status") or pane.get("agent_status") or "")


async def run_herdr_pane_turn(
    pane_id: str,
    prompt: str,
    *,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    idle_timeout: float = 300.0,
    max_timeout: float = 3600.0,
    timeout: float | None = None,
    wait_timeout: float | None = None,
    poll_interval: float = 0.4,
    brain_dir: Path | None = None,
) -> dict[str, Any]:
    """Send prompt to any Herdr pane (`agy` via transcript.jsonl + live tail, or `OmO` via pane read diff)."""
    if timeout is not None:
        max_timeout = float(timeout)
        idle_timeout = min(float(idle_timeout), float(timeout))

    machine, raw_id = parse_herdr_pane_id(pane_id)
    t0 = time.monotonic()
    lock = _pane_lock(pane_id)
    if lock.locked() and on_event is not None:
        await on_event(
            {
                "kind": "live",
                "tool_label": "앞 작업 완료 후 전송 대기 중…",
                "live_tail": "",
                "elapsed_sec": int(time.monotonic() - t0),
                "idle_sec": 0,
                "conversation_id": "",
            }
        )
    async with lock:
        if machine:
            _REMOTE_PANES_CACHE.pop(machine, None)
            _REMOTE_SESSION_CACHE.pop(machine, None)
        target = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
        if not target:
            return {
                "ok": False,
                "error": f"Herdr에서 `{pane_id}` 팬을 찾지 못했습니다.",
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        wait_deadline = (time.monotonic() + float(wait_timeout)) if wait_timeout is not None else None
        wait_sleep = min(1.0, max(0.05, float(poll_interval)))
        last_wait_emit = 0.0
        while target and _pane_terminal_status(target) == "working":
            now = time.monotonic()
            if wait_deadline is not None and now >= wait_deadline:
                break
            if on_event is not None and (last_wait_emit == 0.0 or (now - last_wait_emit) >= 2.0):
                last_wait_emit = now
                await on_event(
                    {
                        "kind": "live",
                        "tool_label": "앞 작업 완료 후 전송 대기 중…",
                        "live_tail": "",
                        "elapsed_sec": int(now - t0),
                        "idle_sec": 0,
                        "conversation_id": target.get("session_id", ""),
                    }
                )
            await asyncio.sleep(wait_sleep)
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
            target = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)

        if not target:
            return {"ok": False, "error": f"Herdr `{pane_id}` 팬이 닫혔습니다.", "duration_ms": int((time.monotonic() - t0) * 1000)}
        if _pane_terminal_status(target) == "working":
            return {"ok": False, "error": f"현재 `{target['display_name']}` 팬이 작업 중입니다.", "duration_ms": int((time.monotonic() - t0) * 1000)}

        session_id = target.get("session_id", "")
        is_agy_transcript = target.get("agent") == "agy" and bool(session_id)
        is_omo_transcript = target.get("agent") == "pi" and not machine and bool(target.get("cwd"))
        omo_cwd = str(target.get("cwd") or "")

        before_max_step = -1
        before_screen = ""
        if is_agy_transcript:
            before_steps = await asyncio.to_thread(
                read_transcript_steps, session_id, brain_dir=brain_dir, machine=machine
            )
            before_max_step = max((int(s.get("step_index", -1)) for s in before_steps), default=-1)
            scr_before = await asyncio.to_thread(read_herdr_pane, pane_id, 60)
            before_screen = scr_before.get("text", "") if scr_before.get("ok") else ""
        elif is_omo_transcript:
            omo_path = await asyncio.to_thread(find_omo_session_file, omo_cwd)
            if omo_path:
                omo_sid, _, before_max_step = await asyncio.to_thread(read_omo_session_steps, omo_path, min_line=10**9)
                if omo_sid:
                    session_id = omo_sid
            scr_before = await asyncio.to_thread(read_herdr_pane, pane_id, 80)
            before_screen = scr_before.get("text", "") if scr_before.get("ok") else ""
        else:
            scr = await asyncio.to_thread(read_herdr_pane, pane_id, 140)
            before_screen = scr.get("text", "")

        clean_prompt = " ".join(ln.strip() for ln in prompt.splitlines() if ln.strip()) or prompt.strip()
        rc1, _, err1 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-text", raw_id, clean_prompt]))
        if rc1 != 0:
            return {"ok": False, "error": f"Herdr send-text 실패: {err1}", "duration_ms": int((time.monotonic() - t0) * 1000)}
        await asyncio.sleep(0.2)
        rc2, _, err2 = await _run_herdr_cmd(_herdr_cmd_args(machine, ["pane", "send-keys", raw_id, "Enter"]))
        if rc2 != 0:
            return {"ok": False, "error": f"Herdr Enter 전송 실패: {err2}", "duration_ms": int((time.monotonic() - t0) * 1000)}

        t_start = time.monotonic()
        if target.get("agent") == "shell":
            shell_deadline = t_start + min(max_timeout, 15.0)
            settle_delay = min(1.6, max(0.25, poll_interval * 4))
            no_change_timeout = min(3.0, max(0.5, poll_interval * 8))
            last_screen = before_screen
            saw_change = False
            last_change = t_start

            while time.monotonic() < shell_deadline:
                await asyncio.sleep(poll_interval)
                now = time.monotonic()
                if machine:
                    _REMOTE_PANES_CACHE.pop(machine, None)
                cur_target = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
                if cur_target is None:
                    return {
                        "ok": False,
                        "error": "Herdr 팬이 닫혔습니다.",
                        "conversation_id": "",
                        "pane_id": pane_id,
                        "duration_ms": int((now - t0) * 1000),
                    }

                new_agent = cur_target.get("agent", "shell")
                if new_agent != "shell":
                    if on_event:
                        await on_event(
                            {
                                "kind": "live",
                                "tool_label": f"에이전트({new_agent}) 시작 확인 중…",
                                "live_tail": "",
                                "elapsed_sec": int(now - t_start),
                                "idle_sec": 0,
                                "conversation_id": cur_target.get("session_id", ""),
                            }
                        )
                    await asyncio.sleep(min(1.0, max(0.15, poll_interval * 2)))
                    return {
                        "ok": True,
                        "text": f"✅ `{target['display_name']}` 터미널에서 에이전트(`{new_agent}`)가 시작되었습니다.",
                        "agent_started": new_agent,
                        "conversation_id": cur_target.get("session_id", ""),
                        "pane_id": pane_id,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                    }

                scr = await asyncio.to_thread(read_herdr_pane, pane_id, 140)
                cur_screen = scr.get("text", "") if scr.get("ok") else last_screen
                if cur_screen != last_screen:
                    last_screen = cur_screen
                    saw_change = True
                    last_change = now
                    if on_event:
                        await on_event(
                            {
                                "kind": "live",
                                "tool_label": "터미널 명령 실행 중…",
                                "live_tail": _trim_live_tail(cur_screen, 14),
                                "elapsed_sec": int(now - t_start),
                                "idle_sec": 0,
                                "conversation_id": "",
                            }
                        )
                elif saw_change and (now - last_change) >= settle_delay:
                    break
                elif not saw_change and (now - t_start) >= no_change_timeout:
                    break

            extracted = extract_shell_output(before_screen, last_screen, clean_prompt) if saw_change else ""
            if extracted:
                final_txt = f"```text\n{extracted}\n```"
            elif saw_change:
                final_txt = "명령을 전송했습니다."
            else:
                final_txt = "터미널에 명령을 전송했습니다. (화면 출력 변화 없음)"
            return {
                "ok": True,
                "text": final_txt,
                "conversation_id": "",
                "pane_id": pane_id,
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        hard_deadline = t_start + max_timeout
        last_activity = t_start
        last_max_step = before_max_step
        last_screen_sig = before_screen
        last_status_emit = 0.0
        seen_user_input = False
        saw_working = False
        latest_reply = ""
        latest_reply_step = -1
        latest_omo_error = ""
        saw_checkpoint_step = -1
        latest_tool_label = ""
        last_pushed_reply = ""
        last_live_sig: tuple[str, str] = ("", "")
        stable_idle_hits = 0
        no_reply_idle_hits = 0
        interrupt_idle_hits = 0
        emitted_question_sig = ""
        last_steps_sig = ""
        last_remote_sess_bust = 0.0

        while time.monotonic() < hard_deadline:
            await asyncio.sleep(poll_interval)
            now = time.monotonic()
            if machine:
                _REMOTE_PANES_CACHE.pop(machine, None)
                if not seen_user_input and (now - last_remote_sess_bust) >= 1.2:
                    _REMOTE_SESSION_CACHE.pop(machine, None)
                    last_remote_sess_bust = now
            cur_target = await asyncio.to_thread(find_herdr_pane_by_id, pane_id)
            if cur_target is None:
                return {
                    "ok": False,
                    "error": "Herdr 팬이 닫혔습니다.",
                    "conversation_id": session_id,
                    "pane_id": pane_id,
                    "duration_ms": int((now - t0) * 1000),
                }

            new_sid = cur_target.get("session_id") or ""
            if (
                new_sid
                and new_sid != session_id
                and not seen_user_input
                and (machine or not is_subagent_transcript(new_sid, brain_dir=brain_dir))
            ):
                session_id = new_sid
                before_max_step = -1
                last_max_step = -1
                is_agy_transcript = cur_target.get("agent") == "agy"
                last_activity = now
            is_working = _pane_terminal_status(cur_target) == "working"
            if is_working:
                saw_working = True

            live_tail = ""
            if is_agy_transcript:
                new_steps = await asyncio.to_thread(
                    read_transcript_steps,
                    session_id,
                    brain_dir=brain_dir,
                    min_step=before_max_step,
                    machine=machine,
                )
                cur_max_step = max((int(s.get("step_index", -1)) for s in new_steps), default=before_max_step)
                for s in new_steps:
                    if s.get("type") == "USER_INPUT":
                        seen_user_input = True
                    elif s.get("type") == "CHECKPOINT" and str(s.get("status") or "").upper() in {"DONE", ""}:
                        saw_checkpoint_step = max(saw_checkpoint_step, int(s.get("step_index", -1)))
                    elif s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE":
                        tc_label = describe_tool_calls(s.get("tool_calls") or [])
                        if tc_label:
                            latest_tool_label = tc_label
                        txt = (s.get("content") or "").strip()
                        if txt:
                            latest_reply = txt
                            latest_reply_step = int(s.get("step_index", -1))

                if cur_max_step > last_max_step:
                    last_max_step = cur_max_step
                    last_activity = now
                    no_reply_idle_hits = 0
                    interrupt_idle_hits = 0

                pending_q = extract_pending_ask_question_from_steps(new_steps, session_id=session_id)
                if pending_q is None and _pane_terminal_status(cur_target) == "blocked":
                    pending_q = await asyncio.to_thread(detect_terminal_approval_prompt, pane_id)
                if pending_q:
                    last_activity = now
                    q_sig = (
                        f"app:{pending_q.get('prompt_id', '')}"
                        if pending_q.get("kind") == "approval"
                        else f"ask:{pending_q.get('step_index', -1)}"
                    )
                    if q_sig != emitted_question_sig:
                        emitted_question_sig = q_sig
                        if on_event:
                            await on_event(
                                {
                                    "kind": "ask_question",
                                    "pending_question": pending_q,
                                    "conversation_id": session_id,
                                }
                            )
                elif emitted_question_sig:
                    emitted_question_sig = ""
                    if on_event:
                        await on_event({"kind": "ask_question_cleared", "conversation_id": session_id})

                cur_steps = extract_task_steps_from_steps(new_steps, session_id=session_id)
                cur_steps_sig = json.dumps(cur_steps, ensure_ascii=False, sort_keys=True) if cur_steps else ""
                if cur_steps_sig != last_steps_sig:
                    last_steps_sig = cur_steps_sig
                    if on_event:
                        await on_event({"kind": "task_steps", "task_steps": cur_steps, "conversation_id": session_id})

                cur_screen_for_interrupt = ""
                if not latest_reply and (is_working or seen_user_input or saw_working):
                    scr = await asyncio.to_thread(read_herdr_pane, pane_id, 50)
                    if scr.get("ok"):
                        cur_screen_for_interrupt = scr.get("text", "")
                        if is_working:
                            live_tail = _trim_live_tail(cur_screen_for_interrupt, 14)
                            if live_tail and live_tail != last_screen_sig:
                                last_screen_sig = live_tail
                                last_activity = now
            else:
                cur_screen_for_interrupt = ""
                scr = await asyncio.to_thread(read_herdr_pane, pane_id, 140)
                after_screen = scr.get("text", "")
                if after_screen != last_screen_sig:
                    last_screen_sig = after_screen
                    last_activity = now
                live_tail = _trim_live_tail(after_screen, 14)

                used_omo_jsonl = False
                if is_omo_transcript:
                    omo_path = await asyncio.to_thread(find_omo_session_file, str(cur_target.get("cwd") or omo_cwd))
                    if omo_path:
                        used_omo_jsonl = True
                        omo_sid, omo_steps, cur_omo_max = await asyncio.to_thread(
                            read_omo_session_steps, omo_path, min_line=before_max_step
                        )
                        if omo_sid and omo_sid != session_id and not seen_user_input:
                            session_id = omo_sid
                            before_max_step = -1
                            _, omo_steps, cur_omo_max = await asyncio.to_thread(
                                read_omo_session_steps, omo_path, min_line=-1
                            )
                        if cur_omo_max > last_max_step:
                            last_max_step = cur_omo_max
                            last_activity = now
                        for s in omo_steps:
                            if s["kind"] == "user":
                                seen_user_input = True
                            elif s["kind"] == "final_reply":
                                seen_user_input = True
                                latest_reply = s["content"]
                                latest_reply_step = int(s["step_index"])
                                latest_omo_error = ""
                            elif s["kind"] == "error_reply":
                                seen_user_input = True
                                latest_omo_error = s["content"]

                if not used_omo_jsonl:
                    extracted = extract_omo_reply(before_screen, after_screen, clean_prompt)
                    if extracted:
                        latest_reply = extracted
                    seen_user_input = True

            if latest_reply and latest_reply != last_pushed_reply and on_event:
                last_pushed_reply = latest_reply
                await on_event({"kind": "full", "text": latest_reply, "conversation_id": session_id})
            elif not latest_reply and on_event:
                live_sig = (latest_tool_label, live_tail)
                if live_sig != last_live_sig or (now - last_status_emit) >= 5.0:
                    last_live_sig = live_sig
                    last_status_emit = now
                    await on_event(
                        {
                            "kind": "live",
                            "tool_label": latest_tool_label or ("터미널 처리 중…" if is_working else "응답 대기 중…"),
                            "live_tail": live_tail,
                            "elapsed_sec": int(now - t_start),
                            "idle_sec": int(now - last_activity),
                            "conversation_id": session_id,
                        }
                    )

            is_done_state = _pane_terminal_status(cur_target) in {"idle", "done", "shell"}
            if seen_user_input and latest_reply and is_done_state:
                if is_agy_transcript and (saw_working or latest_reply_step >= 0):
                    await asyncio.sleep(min(0.25, max(0.01, poll_interval)))
                    steps_final = await asyncio.to_thread(
                        read_transcript_steps,
                        session_id,
                        brain_dir=brain_dir,
                        min_step=before_max_step,
                        machine=machine,
                    )
                    for s in steps_final:
                        if s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE":
                            txt = (s.get("content") or "").strip()
                            if txt:
                                latest_reply = txt
                                latest_reply_step = int(s.get("step_index", -1))
                    break
                stable_idle_hits += 1
                if stable_idle_hits >= 2:
                    break
            elif is_omo_transcript and not latest_reply and latest_omo_error and is_done_state:
                stable_idle_hits += 1
                if stable_idle_hits >= 2:
                    latest_reply = latest_omo_error
                    break
            elif seen_user_input and not latest_reply and saw_checkpoint_step >= 0 and is_done_state:
                stable_idle_hits += 1
                if stable_idle_hits >= 2:
                    scr_done = await asyncio.to_thread(read_herdr_pane, pane_id, 120)
                    latest_reply = extract_compact_summary(
                        scr_done.get("text", "") if scr_done.get("ok") else "",
                        "",
                    )
                    latest_reply_step = saw_checkpoint_step
                    break
            elif not latest_reply and is_done_state and _MANUAL_INTERRUPT_TS.get(pane_id, 0.0) >= t_start:
                if last_steps_sig and on_event:
                    await on_event({"kind": "task_steps", "task_steps": None, "conversation_id": session_id})
                return {
                    "ok": True,
                    "cancelled": True,
                    "text": "⏹️ 사용자에 의해 작업이 중단되었습니다.",
                    "conversation_id": session_id,
                    "pane_id": pane_id,
                    "step_index": last_max_step,
                    "duration_ms": int((now - t0) * 1000),
                }
            elif (
                is_agy_transcript
                and (seen_user_input or saw_working)
                and not latest_reply
                and is_done_state
                and detect_turn_interrupted_on_screen(before_screen, cur_screen_for_interrupt, clean_prompt)
            ):
                interrupt_idle_hits += 1
                if interrupt_idle_hits >= 2:
                    final_steps = await asyncio.to_thread(
                        read_transcript_steps,
                        session_id,
                        brain_dir=brain_dir,
                        min_step=before_max_step,
                        machine=machine,
                    )
                    for s in final_steps:
                        if s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE":
                            txt = (s.get("content") or "").strip()
                            if txt:
                                latest_reply = txt
                                latest_reply_step = int(s.get("step_index", -1))
                    if latest_reply:
                        break
                    if last_steps_sig and on_event:
                        await on_event({"kind": "task_steps", "task_steps": None, "conversation_id": session_id})
                    return {
                        "ok": True,
                        "cancelled": True,
                        "text": "⏹️ 사용자에 의해 작업이 중단되었습니다.",
                        "conversation_id": session_id,
                        "pane_id": pane_id,
                        "step_index": last_max_step,
                        "duration_ms": int((now - t0) * 1000),
                    }
            elif (
                is_agy_transcript
                and saw_working
                and seen_user_input
                and not latest_reply
                and is_done_state
                and cur_max_step == last_max_step
            ):
                interrupt_idle_hits = 0
                no_reply_idle_hits += 1
                if no_reply_idle_hits >= 6:
                    final_steps = await asyncio.to_thread(
                        read_transcript_steps,
                        session_id,
                        brain_dir=brain_dir,
                        min_step=before_max_step,
                        machine=machine,
                    )
                    for s in final_steps:
                        if s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE":
                            txt = (s.get("content") or "").strip()
                            if txt:
                                latest_reply = txt
                                latest_reply_step = int(s.get("step_index", -1))
                    if latest_reply:
                        break
                    if last_steps_sig and on_event:
                        await on_event({"kind": "task_steps", "task_steps": None, "conversation_id": session_id})
                    return {
                        "ok": True,
                        "cancelled": True,
                        "text": "⏹️ 작업이 중단되었습니다. (응답 없이 종료)",
                        "conversation_id": session_id,
                        "pane_id": pane_id,
                        "step_index": last_max_step,
                        "duration_ms": int((now - t0) * 1000),
                    }
            else:
                stable_idle_hits = 0
                interrupt_idle_hits = 0
                no_reply_idle_hits = 0

            if (now - last_activity) >= idle_timeout:
                if latest_reply:
                    break
                return {
                    "ok": False,
                    "timed_out": True,
                    "reason": "stalled",
                    "before_max_step": before_max_step,
                    "error": f"`{target['display_name']}`에서 {max(1, int(idle_timeout // 60))}분 이상 진행 변화가 없어 대기를 종료했습니다 (터미널 보기에서 승인·입력 대기 중인지 확인해 주세요). 작업이 뒤늦게 완료되면 응답이 자동으로 채워집니다.",
                    "conversation_id": session_id,
                    "pane_id": pane_id,
                    "duration_ms": int((now - t0) * 1000),
                }

        if not latest_reply:
            return {
                "ok": False,
                "timed_out": True,
                "reason": "max_timeout",
                "before_max_step": before_max_step,
                "error": f"`{target['display_name']}` 최대 대기 시간({max(1, int(max_timeout // 60))}분)을 초과했습니다. 작업이 완료되면 응답이 자동으로 동기화됩니다.",
                "conversation_id": session_id,
                "pane_id": pane_id,
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }

        if last_steps_sig and on_event:
            await on_event({"kind": "task_steps", "task_steps": None, "conversation_id": session_id})

        return {
            "ok": True,
            "text": latest_reply,
            "conversation_id": session_id,
            "pane_id": pane_id,
            "step_index": latest_reply_step,
            "before_max_step": before_max_step,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }


async def run_herdr_agy_turn(
    prompt: str,
    *,
    match_text: str = "[my-agent]",
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    idle_timeout: float = 300.0,
    max_timeout: float = 3600.0,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper matching a Herdr pane by title substring."""
    target = await asyncio.to_thread(find_herdr_agent, match_text)
    if not target:
        return {"ok": False, "error": f"Herdr에서 `{match_text}` agy 팬을 찾지 못했습니다."}
    return await run_herdr_pane_turn(
        target["pane_id"],
        prompt,
        on_event=on_event,
        idle_timeout=idle_timeout,
        max_timeout=max_timeout,
        timeout=timeout,
    )


async def run_agy_turn(
    prompt: str,
    cwd: str = "",
    *,
    conversation_id: str | None = None,
    model: str | None = None,
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run `agy -p` non-interactively with stream-json output and forward streaming deltas."""
    t0 = time.monotonic()
    resolved_cwd = (cwd or os.environ.get("ACC_WORKSPACE_DIR") or str(Path.home())).strip()
    cmd = ["agy", "-p", prompt, "--output-format", "stream-json", "--mode", "accept-edits"]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if model:
        cmd.extend(["--model", model])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=resolved_cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=10 * 1024 * 1024,
    )

    chunks: list[str] = []
    errors: list[str] = []
    detected_conv_id = conversation_id or ""
    final_result_text = ""

    async def _read_stdout() -> None:
        nonlocal detected_conv_id, final_result_text
        assert proc.stdout is not None
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", "replace")
            parsed = parse_agy_stream_line(line)

            if parsed["conversation_id"]:
                detected_conv_id = parsed["conversation_id"]
            if parsed["raw_text"]:
                chunks.append(parsed["raw_text"])
                if on_event:
                    await on_event({"kind": "text", "text": parsed["raw_text"], "conversation_id": detected_conv_id})
            if parsed["delta_text"]:
                chunks.append(parsed["delta_text"])
                if on_event:
                    await on_event({"kind": "delta", "text": parsed["delta_text"], "conversation_id": detected_conv_id})
            if parsed["final_text"]:
                final_result_text = parsed["final_text"]
            if parsed["error_text"]:
                errors.append(parsed["error_text"])

    async def _read_stderr() -> str:
        assert proc.stderr is not None
        data = await proc.stderr.read()
        return data.decode("utf-8", "replace").strip()

    try:
        _, err_text = await asyncio.wait_for(asyncio.gather(_read_stdout(), _read_stderr()), timeout=timeout)
        rc = await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "ok": False,
            "error": f"agy 실행 시간 초과 ({timeout}s)",
            "conversation_id": detected_conv_id,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    output_text = final_result_text.strip() or "".join(chunks).strip()
    if not output_text:
        reason = "; ".join(errors) or err_text or f"agy가 빈 응답을 반환했습니다 (exit={rc})"
        return {
            "ok": False,
            "error": reason,
            "conversation_id": detected_conv_id,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    return {
        "ok": True,
        "text": output_text,
        "conversation_id": detected_conv_id,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


def list_running_agy_processes() -> list[dict[str, str]]:
    """Return summary of currently running local agy CLI processes."""
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid,lstart,command"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return []
        result: list[dict[str, str]] = []
        for line in proc.stdout.splitlines():
            if "/agy" in line or line.strip().endswith("agy") or " agy " in line:
                if "ps -eo" in line or "grep" in line:
                    continue
                parts = line.strip().split(None, 6)
                if len(parts) >= 7:
                    result.append(
                        {
                            "pid": parts[0],
                            "started": " ".join(parts[1:6]),
                            "command": parts[6][:160],
                        }
                    )
        return result
    except Exception:
        return []


def check_agy_binary(herdr_match: str = "") -> dict[str, Any]:
    if herdr_match:
        found = find_herdr_agent(herdr_match)
        if found:
            return {"ok": True, "mode": "herdr", **found}
        return {"ok": False, "mode": "herdr", "error": f"Herdr에서 `{herdr_match}` agy 팬을 찾지 못했습니다."}
    try:
        proc = subprocess.run(["agy", "--version"], capture_output=True, text=True, timeout=5)
        return {"ok": proc.returncode == 0, "version": proc.stdout.strip() or proc.stderr.strip()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
