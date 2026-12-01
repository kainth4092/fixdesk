"""
Telegram Bot Channel Adapter (HTTP Long Polling + Thread Reply)
---------------------------------------------------------------
Uses Telegram Bot API `getUpdates` over outbound HTTPS (`httpx`) so no public
inbound webhook port is required on a laptop or EC2 Docker host.

Environment variables (from .env):
- TELEGRAM_BOT_TOKEN
- TELEGRAM_ALLOWED_USERS   (comma-separated numeric user IDs or @usernames)
- TELEGRAM_ALLOWED_CHATS   (optional comma-separated numeric chat IDs)
- TELEGRAM_POLL_TIMEOUT    (optional long-poll seconds, default 20)
"""

import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx

from backend.support.adapters import (
    ChannelAdapter,
    NormalizedChannelMessage,
    normalize_message_text,
)
from backend.support.security import parse_allowlist, redact_secrets, sanitize_channel_reply
from project_init.config import resolve_target_project

logger = logging.getLogger("support_channel_telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"


def _extract_attachments(msg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Collect safe attachment metadata (no binary downloads or secret tokens)."""
    attachments: List[Dict[str, Any]] = []
    doc = msg.get("document")
    if isinstance(doc, dict):
        attachments.append(
            {
                "kind": "document",
                "name": str(doc.get("file_name") or "attachment"),
                "mime_type": str(doc.get("mime_type") or "application/octet-stream"),
                "size": int(doc.get("file_size") or 0),
            }
        )
    photos = msg.get("photo")
    if isinstance(photos, list) and photos:
        largest = photos[-1] if isinstance(photos[-1], dict) else {}
        attachments.append(
            {
                "kind": "photo",
                "name": "photo.jpg",
                "mime_type": "image/jpeg",
                "size": int(largest.get("file_size") or 0),
            }
        )
    for media_key in ("audio", "video", "voice"):
        media = msg.get(media_key)
        if isinstance(media, dict):
            attachments.append(
                {
                    "kind": media_key,
                    "name": str(media.get("file_name") or f"{media_key}.bin"),
                    "mime_type": str(media.get("mime_type") or f"{media_key}/*"),
                    "size": int(media.get("file_size") or 0),
                }
            )
    return attachments


class TelegramAdapter(ChannelAdapter):
    """Telegram Bot API long-polling and reply adapter."""

    channel_name = "telegram"

    def _config(self) -> Dict[str, Any]:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if token.startswith(("your_", "placeholder_")):
            token = ""
        try:
            poll_timeout = max(5, min(50, int(os.environ.get("TELEGRAM_POLL_TIMEOUT", "20").strip() or "20")))
        except ValueError:
            poll_timeout = 20
        return {
            "bot_token": token,
            "poll_timeout": poll_timeout,
        }

    def is_configured(self) -> bool:
        return bool(self._config()["bot_token"])

    def allowed_users(self) -> set[str]:
        return parse_allowlist("TELEGRAM_ALLOWED_USERS")

    def allowed_chats(self) -> set[str]:
        return parse_allowlist("TELEGRAM_ALLOWED_CHATS")

    def allowlist(self) -> set[str]:
        return self.allowed_users() | self.allowed_chats()

    def is_sender_allowed(self, message: NormalizedChannelMessage) -> bool:
        users = self.allowed_users()
        chats = self.allowed_chats()
        # Fail closed when neither user nor chat allowlist is configured.
        if not users and not chats:
            logger.warning("[Telegram] Rejected message: TELEGRAM_ALLOWED_USERS and TELEGRAM_ALLOWED_CHATS are empty.")
            return False

        sender_id = (message.sender_id or "").strip().lower()
        username = str((message.metadata or {}).get("username") or "").strip().lower()
        chat_id = str((message.metadata or {}).get("chat_id") or "").strip().lower()

        if users:
            user_candidates = {c for c in (sender_id, username, f"@{username.lstrip('@')}" if username else "") if c}
            if not any(cand in users for cand in user_candidates):
                logger.warning(f"[Telegram] Ignored unauthorized sender '{sender_id}'.")
                return False

        if chats and chat_id not in chats:
            logger.warning(f"[Telegram] Ignored unauthorized chat '{chat_id}'.")
            return False

        return True

    def parse_incoming(self, payload: Dict[str, Any]) -> NormalizedChannelMessage:
        """Normalize a raw Telegram update JSON or message dict into NormalizedChannelMessage."""
        msg = payload.get("message") if isinstance(payload.get("message"), dict) else payload
        sender = msg.get("from") or {}
        chat = msg.get("chat") or {}

        sender_id = str(sender.get("id") or payload.get("sender_id") or "tg_unknown").strip()
        username = str(sender.get("username") or "").strip()
        first_name = str(sender.get("first_name") or "").strip()
        last_name = str(sender.get("last_name") or "").strip()
        full_name = " ".join(p for p in (first_name, last_name) if p).strip()
        sender_name = str(payload.get("sender_name") or full_name or (f"@{username}" if username else sender_id)).strip()

        chat_id = str(chat.get("id") or payload.get("chat_id") or sender_id).strip()
        message_id = str(msg.get("message_id") or payload.get("message_id") or "").strip()
        topic_id = msg.get("message_thread_id") or payload.get("message_thread_id")
        reply_to = msg.get("reply_to_message") if isinstance(msg.get("reply_to_message"), dict) else {}
        reply_to_id = str(reply_to.get("message_id") or payload.get("reply_to_message_id") or "").strip()

        raw_text = str(msg.get("text") or msg.get("caption") or payload.get("text") or "").strip()
        clean_text, original_raw, _was_truncated = normalize_message_text(raw_text)
        attachments = _extract_attachments(msg)

        ts_epoch = msg.get("date")
        if isinstance(ts_epoch, (int, float)):
            ts_iso = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
        else:
            ts_iso = str(payload.get("timestamp") or datetime.now(timezone.utc).isoformat())

        # Group forum topics under their topic ID; otherwise group direct replies to the parent message ID.
        if topic_id:
            thread_id = f"{chat_id}:topic:{topic_id}"
        elif reply_to_id:
            thread_id = f"{chat_id}:{reply_to_id}"
        else:
            thread_id = f"{chat_id}:{message_id}" if message_id else chat_id

        ext_id = f"tg_{chat_id}_{message_id}" if message_id else None

        thread_url: Optional[str] = None
        chat_type = str(chat.get("type") or "").lower()
        chat_username = str(chat.get("username") or "").strip()
        if chat_username and message_id:
            thread_url = f"https://t.me/{chat_username}/{message_id}"
        elif chat_id.startswith("-100") and message_id:
            internal_id = chat_id[4:]
            thread_url = f"https://t.me/c/{internal_id}/{message_id}"
        elif chat_type == "private":
            thread_url = f"tg://user?id={sender_id}" if sender_id.isdigit() else None

        target_project = resolve_target_project(
            channel=self.channel_name,
            channel_ref=chat_id,
            text=clean_text,
            explicit_project=payload.get("target_project"),
        )

        return NormalizedChannelMessage(
            sender_name=sender_name,
            sender_id=sender_id,
            sender_email=None,
            channel=self.channel_name,
            text=clean_text,
            raw_text=original_raw,
            timestamp=ts_iso,
            thread_id=thread_id,
            external_message_id=ext_id,
            thread_url=thread_url,
            attachments=attachments,
            target_project=target_project,
            metadata={
                "chat_id": chat_id,
                "chat_type": chat_type or "private",
                "username": f"@{username.lstrip('@')}" if username else "",
                "message_id": message_id,
                "reply_to_message_id": reply_to_id,
                "message_thread_id": str(topic_id) if topic_id else "",
            },
        )

    def send_reply(
        self,
        thread_id: Optional[str],
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        cfg = self._config()
        token = cfg["bot_token"]
        if not token:
            return False

        meta = metadata or {}
        chat_id = str(meta.get("chat_id") or "").strip()
        reply_to_id = str(meta.get("message_id") or "").strip()
        topic_id = str(meta.get("message_thread_id") or "").strip()

        if not chat_id and thread_id and ":" in thread_id:
            parts = thread_id.split(":")
            chat_id = parts[0]
            if not reply_to_id and len(parts) == 2:
                reply_to_id = parts[1]
        elif not chat_id and thread_id:
            chat_id = thread_id

        if not chat_id:
            return False

        safe_text = sanitize_channel_reply(text, max_length=3500)
        body: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": safe_text,
            "disable_web_page_preview": True,
        }
        if reply_to_id and reply_to_id.isdigit():
            body["reply_parameters"] = {"message_id": int(reply_to_id), "allow_sending_without_reply": True}
        if topic_id and topic_id.isdigit():
            body["message_thread_id"] = int(topic_id)

        url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, json=body)
                data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                if resp.status_code != 200 or not data.get("ok"):
                    err_desc = redact_secrets(str(data.get("description") or f"HTTP {resp.status_code}"))
                    logger.warning(f"[Telegram] sendMessage failed: {err_desc}")
                    return False
                sent_msg = data.get("result") or {}
                if isinstance(sent_msg, dict) and sent_msg.get("message_id"):
                    meta["last_reply_message_id"] = str(sent_msg["message_id"])
                return True
        except Exception as exc:
            logger.error(f"[Telegram] send_reply failed: {redact_secrets(str(exc))}")
            return False

    def poll_once(
        self,
        on_message: Callable[[Dict[str, Any]], None],
        offset: Optional[int] = None,
    ) -> Optional[int]:
        """Run a single Telegram `getUpdates` call and return the next update offset."""
        cfg = self._config()
        token = cfg["bot_token"]
        if not token:
            return offset

        poll_timeout = cfg["poll_timeout"]
        params: Dict[str, Any] = {
            "timeout": poll_timeout,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            params["offset"] = offset

        url = f"{TELEGRAM_API_BASE}/bot{token}/getUpdates"
        with httpx.Client(timeout=float(poll_timeout + 10)) as client:
            resp = client.get(url, params=params)
            if resp.status_code != 200:
                raise RuntimeError(f"Telegram getUpdates returned HTTP {resp.status_code}")
            payload = resp.json()
            if not payload.get("ok"):
                raise RuntimeError(str(payload.get("description") or "Telegram API error"))

        next_offset = offset
        for update in payload.get("result") or []:
            upd_id = update.get("update_id")
            if isinstance(upd_id, int):
                next_offset = max(next_offset or 0, upd_id + 1)

            msg = update.get("message")
            if not isinstance(msg, dict):
                continue
            if (msg.get("from") or {}).get("is_bot"):
                continue
            if not (msg.get("text") or msg.get("caption") or "").strip():
                continue

            on_message(update)
        return next_offset

    def run_polling_loop(
        self,
        stop_event: threading.Event,
        on_message: Callable[[Dict[str, Any]], None],
        on_status: Optional[Callable[[str, Optional[str]], None]] = None,
    ) -> None:
        """Continuously long-poll Telegram updates until stop_event is set."""
        if not self.is_configured():
            logger.info("Telegram channel skipped: TELEGRAM_BOT_TOKEN not configured.")
            if on_status:
                on_status("not_configured", None)
            return

        logger.info("[Telegram] Long polling started (outbound HTTPS getUpdates).")
        offset: Optional[int] = None
        first_ok_reported = False

        while not stop_event.is_set():
            try:
                offset = self.poll_once(on_message, offset=offset)
                if on_status and not first_ok_reported:
                    on_status("connected", None)
                    first_ok_reported = True
                elif on_status:
                    on_status("connected", None)
            except Exception as exc:
                first_ok_reported = False
                err = redact_secrets(str(exc))
                logger.error(f"[Telegram] Polling error: {err}")
                if on_status:
                    on_status("error", err)
                stop_event.wait(5.0)
                continue
            stop_event.wait(0.2)
