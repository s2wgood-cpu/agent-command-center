"""Best-effort notifications via macOS Notification Center, Discord, and Slack webhooks."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import Any

import aiohttp

log = logging.getLogger("hub.notifier")


async def send_notifications(settings: dict[str, Any], title: str, message: str) -> None:
    """Fire configured notification channels asynchronously without failing caller."""
    tasks: list[asyncio.Future[Any] | Any] = []

    if settings.get("macos_notify", False) and sys.platform == "darwin":
        tasks.append(_send_macos_notification(title, message))

    discord_url = (settings.get("discord_webhook_url") or "").strip()
    if discord_url:
        tasks.append(_post_webhook(discord_url, {"content": f"**[{title}]**\n{message}"}))

    slack_url = (settings.get("slack_webhook_url") or "").strip()
    if slack_url:
        tasks.append(_post_webhook(slack_url, {"text": f"*[{title}]*\n{message}"}))

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _send_macos_notification(title: str, message: str) -> None:
    safe_title = json.dumps(title[:80], ensure_ascii=False)
    safe_msg = json.dumps(message[:200], ensure_ascii=False)
    script = f"display notification {safe_msg} with title {safe_title}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=5)
    except Exception as exc:
        log.debug("macOS notify skipped: %s", exc)


async def _post_webhook(url: str, payload: dict[str, Any]) -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as resp:
                if resp.status >= 400:
                    log.warning("Webhook %s returned %s", url[:40], resp.status)
    except Exception as exc:
        log.warning("Webhook post failed: %s", exc)
