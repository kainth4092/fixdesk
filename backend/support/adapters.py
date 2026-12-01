"""
Channel Adapter Abstraction & Factory for Support Desk:
Defines the common normalized inbound/outbound contract shared by all channels
(Telegram, Email, Slack, Microsoft Teams stub, Webhook, and Simulated).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from html.parser import HTMLParser
import html as html_lib
import logging
import os
import re
from typing import Dict, Any, List, Optional, Tuple

from backend.support.security import sanitize_channel_reply
from project_init.config import resolve_target_project

logger = logging.getLogger("support_adapters")

MAX_CHANNEL_MESSAGE_CHARS = int(os.environ.get("MAX_CHANNEL_MESSAGE_CHARS", "4000") or "4000")
MAX_AUDIT_RAW_CHARS = 16000


class _HtmlStripper(HTMLParser):
    """Lightweight stdlib HTML-to-plain-text extractor."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        low = tag.lower()
        if low in ("script", "style"):
            self._skip_depth += 1
        elif low in ("br", "p", "div", "li", "tr"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif low in ("p", "div", "li"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def strip_html(raw_text: str) -> str:
    """Strip HTML/script tags safely while preserving readable plain text."""
    if not raw_text:
        return ""
    if "<" not in raw_text and ">" not in raw_text:
        return html_lib.unescape(raw_text).strip()
    stripper = _HtmlStripper()
    try:
        stripper.feed(raw_text)
        stripper.close()
        stripped = stripper.get_text()
        if stripped:
            return stripped
    except Exception:
        pass
    no_tags = re.sub(r"<[^>]+>", " ", raw_text)
    return html_lib.unescape(re.sub(r"\s+", " ", no_tags)).strip()


def normalize_message_text(
    raw_text: str,
    max_length: int = MAX_CHANNEL_MESSAGE_CHARS,
) -> Tuple[str, str, bool]:
    """
    Normalize inbound message text:
    - Preserves original text untouched (bounded for DB safety) for audit logs
    - Strips HTML and caps length for safe classification & UI display
    """
    original = str(raw_text or "").strip()
    if len(original) > MAX_AUDIT_RAW_CHARS:
        original = original[:MAX_AUDIT_RAW_CHARS]
    cleaned = strip_html(original)
    was_truncated = False
    if len(cleaned) > max_length:
        if max_length <= 0:
            cleaned = ""
        elif max_length <= 3:
            cleaned = cleaned[:max_length]
        else:
            cleaned = cleaned[: max_length - 3].rstrip() + "..."
        was_truncated = True
    return cleaned, original, was_truncated


@dataclass
class NormalizedChannelMessage:
    """Normalized ticket input contract produced by every channel adapter."""
    sender_name: str
    sender_id: str
    channel: str
    text: str
    timestamp: str
    thread_id: Optional[str] = None
    sender_email: Optional[str] = None
    external_message_id: Optional[str] = None
    thread_url: Optional[str] = None
    raw_text: Optional[str] = None
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    target_project: str = "fixdesk"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.raw_text is None:
            self.raw_text = self.text

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ChannelAdapter(ABC):
    """Abstract Base Class for Support Desk communication channel adapters."""

    channel_name: str = "base"

    def is_configured(self) -> bool:
        """Returns True if required environment credentials are present."""
        return False

    def is_sender_allowed(self, message: NormalizedChannelMessage) -> bool:
        """Checks whether the sender/chat/channel is permitted by .env allowlists."""
        return True

    @abstractmethod
    def parse_incoming(self, payload: Dict[str, Any]) -> NormalizedChannelMessage:
        """Parses a channel-specific payload into a NormalizedChannelMessage."""
        pass

    @abstractmethod
    def send_reply(
        self,
        thread_id: Optional[str],
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Sends a sanitized status or resolution reply back to the original thread."""
        pass

    def send_notification(
        self,
        destination: str,
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Backwards-compatible alias delegating outbound notifications to send_reply."""
        return self.send_reply(thread_id=destination, text=text, metadata=metadata)


class WebhookAdapter(ChannelAdapter):
    """Standard HTTP JSON Webhook adapter for API integrations."""

    channel_name = "webhook"

    def is_configured(self) -> bool:
        return True

    def parse_incoming(self, payload: Dict[str, Any]) -> NormalizedChannelMessage:
        sender_name = (
            payload.get("client_name")
            or payload.get("sender_name")
            or payload.get("sender")
            or "Client User"
        )
        sender_email = (
            payload.get("client_email")
            or payload.get("sender_email")
            or payload.get("email")
            or "client@example.com"
        )
        raw_text = str(
            payload.get("message")
            or payload.get("text")
            or payload.get("query")
            or ""
        ).strip()
        channel = (payload.get("channel") or self.channel_name).lower()
        clean_text, original_raw, _ = normalize_message_text(raw_text)
        target_project = resolve_target_project(
            channel=channel,
            channel_ref=payload.get("channel_id") or payload.get("thread_id"),
            text=clean_text,
            explicit_project=payload.get("target_project"),
        )
        raw_attachments = payload.get("attachments") or []
        attachments = [
            {
                "kind": str(a.get("kind") or "attachment"),
                "name": str(a.get("name") or "file"),
                "mime_type": str(a.get("mime_type") or "application/octet-stream"),
                "size": int(a.get("size") or 0),
            }
            for a in raw_attachments
            if isinstance(a, dict)
        ]
        return NormalizedChannelMessage(
            sender_name=str(sender_name),
            sender_id=str(payload.get("sender_id") or sender_email or sender_name),
            sender_email=str(sender_email),
            channel=channel,
            text=clean_text,
            raw_text=original_raw,
            timestamp=payload.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            thread_id=payload.get("thread_id"),
            external_message_id=payload.get("external_message_id"),
            thread_url=payload.get("thread_url"),
            attachments=attachments,
            target_project=target_project,
            metadata=payload.get("metadata") or {},
        )

    def send_reply(
        self,
        thread_id: Optional[str],
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        safe_text = sanitize_channel_reply(text)
        logger.info(f"[WebhookAdapter] Reply recorded for thread {thread_id}: {safe_text[:80]}")
        return True


class SimulatedAdapter(WebhookAdapter):
    """Adapter for operator-entered test incidents from the Support Desk UI modal."""

    channel_name = "simulated"


def get_channel_adapter(channel: str = "webhook") -> ChannelAdapter:
    """Factory helper returning the adapter corresponding to a channel identifier."""
    ch = (channel or "webhook").strip().lower()
    if ch == "telegram":
        from backend.support.channels.telegram import TelegramAdapter
        return TelegramAdapter()
    if ch == "email":
        from backend.support.channels.email import EmailAdapter
        return EmailAdapter()
    if ch == "slack":
        from backend.support.channels.slack import SlackAdapter
        return SlackAdapter()
    if ch in ("teams", "msteams"):
        from backend.support.channels.teams import TeamsAdapterStub
        return TeamsAdapterStub()
    if ch == "simulated":
        return SimulatedAdapter()
    return WebhookAdapter()


# Re-export channel adapters for backwards-compatible imports
from backend.support.channels.telegram import TelegramAdapter  # noqa: E402, F401
from backend.support.channels.slack import SlackAdapterStub  # noqa: E402, F401
from backend.support.channels.teams import TeamsAdapterStub  # noqa: E402, F401
