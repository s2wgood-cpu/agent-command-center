#!/usr/bin/env python3
"""ACC Group Room CLI (`acc-room`) for Herdr panes and local scripts."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _base_url() -> str:
    return os.environ.get("ACC_URL", "http://127.0.0.1:8795").rstrip("/")


def _request_json(method: str, url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        detail = body
        try:
            parsed = json.loads(body)
            detail = str(parsed.get("detail") or parsed.get("error") or body)
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ACC 연결 실패 ({url}): {exc.reason}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="acc-room", description="ACC 단톡방 조회 및 봇 명의 게시 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="단톡방 목록 조회")
    p_list.add_argument("--json", action="store_true", help="JSON 원본 출력")

    p_post = sub.add_parser("post", help="단톡방에 봇 명의로 메시지 게시")
    p_post.add_argument("room", help="단톡방 ID 또는 방 이름")
    p_post.add_argument("message", nargs="*", help="게시할 메시지 (생략 시 --stdin 또는 파이프 입력 사용)")
    p_post.add_argument("--as", dest="sender_key", default="", help="발신자 키 (예: herdr:w2:p28, relay, agent:my-bot)")
    p_post.add_argument("--label", dest="sender_label", default="", help="표시 이름 (선택)")
    p_post.add_argument("--color", dest="sender_color", default="", help="배지 색상 hex (선택)")
    trig_grp = p_post.add_mutually_exclusive_group()
    trig_grp.add_argument("--trigger", action="store_true", default=False, help="게시 후 단톡방 다른 봇 반응도 받기")
    trig_grp.add_argument("--no-trigger", action="store_true", default=False, help="토론방이어도 다른 봇 반응 없이 조용히 게시")
    p_post.add_argument("--stdin", action="store_true", help="표준 입력(stdin)에서 본문 읽기")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    base = _base_url()

    try:
        if args.cmd == "list":
            res = _request_json("GET", f"{base}/api/rooms")
            rooms = list(res.get("rooms") or [])
            if args.json:
                print(json.dumps(rooms, ensure_ascii=False, indent=2))
                return 0
            if not rooms:
                print("등록된 단톡방이 없습니다.")
                return 0
            for r in rooms:
                members = ", ".join(str(m.get("label") or m.get("key") or "") for m in (r.get("members") or []))
                print(f"[{r.get('id')}] {r.get('name')} ({r.get('mode', 'mention')}) · 멤버: {members}")
            return 0

        if args.cmd == "post":
            if args.stdin or (not args.message and not sys.stdin.isatty()):
                text = sys.stdin.read().strip()
            else:
                text = " ".join(args.message).strip()
            if not text:
                print("[ERR] 게시할 메시지가 비어 있습니다.", file=sys.stderr)
                return 2

            sender_key = str(args.sender_key or "").strip()
            if not sender_key:
                pane_id = str(os.environ.get("HERDR_PANE_ID") or "").strip()
                if pane_id:
                    sender_key = f"herdr:{pane_id}"

            payload: dict[str, Any] = {
                "content": text,
                "sender_key": sender_key,
                "sender_label": str(args.sender_label or "").strip(),
                "sender_color": str(args.sender_color or "").strip(),
            }
            if args.trigger:
                payload["trigger_replies"] = True
            elif args.no_trigger:
                payload["trigger_replies"] = False
            room_q = urllib.parse.quote(str(args.room), safe="")
            res = _request_json("POST", f"{base}/api/rooms/{room_q}/post", payload)
            msg = res.get("message") or {}
            meta = msg.get("meta") or {}
            sender_lbl = meta.get("sender_label") or msg.get("sender") or sender_key or "봇"
            extra = ""
            if res.get("already_running"):
                extra = " (이미 토론 진행 중)"
            elif res.get("triggered"):
                extra = f" (자동 토론 시작: {len(res.get('triggered_speakers') or [])}명)"
            print(f"[OK] 단톡방 '{res.get('room_name', args.room)}'에 게시됨 (msg #{msg.get('id')}, sender={sender_lbl}){extra}")
            return 0
    except RuntimeError as exc:
        print(f"[ERR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
