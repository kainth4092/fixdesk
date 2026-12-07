"""
Microsoft Teams Channel Adapter (Microsoft 365 Agents SDK Pattern)
------------------------------------------------------------------
Note: Legacy Bot Framework SDK packages are archived (servicing ended Dec 31, 2025).
This adapter follows Microsoft's current Microsoft 365 Agents SDK architecture:
- Packages: `microsoft-agents-hosting-core`, `microsoft-agents-activity`,
  `microsoft-agents-authentication-msal` (1.9.x/1.10.x)
- Security: Verifies inbound Entra ID / Bot Connector JWT Bearer signatures (`PyJWT` +
  `cryptography` JWKS) or Teams Outgoing Webhook HMAC-SHA256 signatures, enforces
  tenant/team/channel/user allowlists, and sends outbound replies via Entra OAuth2.
- Disabled cleanly by default (`503` on webhook) unless Teams env vars exist in `.env`.
See `docs/TEAMS_SETUP.md` for IT administrator setup instructions.
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import httpx
import jwt

from backend.hardening import retry_with_backoff
from backend.support.adapters import (
    ChannelAdapter,
    NormalizedChannelMessage,
    normalize_message_text,
)
from backend.support.security import parse_allowlist, redact_secrets, sanitize_channel_reply
from project_init.config import resolve_target_project

logger = logging.getLogger("support_channel_teams")

MICROSOFT_OPENID_CONFIG_URLS = (
    "https://login.botframework.com/v1/.well-known/openidconfiguration",
    "https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration",
)

_AT_MENTION_RE = re.compile(r"<at\b[^>]*>.*?</at>", re.IGNORECASE | re.DOTALL)
_JWKS_CACHE: Dict[str, Any] = {"keys": [], "fetched_at": 0.0}
_JWKS_TTL_SECONDS = 3600


class TeamsAuthError(PermissionError):
    """Raised when an inbound Teams webhook fails JWT or HMAC authentication."""


def validate_teams_workflow_webhook_url(url: str) -> str:
    """Validate that a Teams Workflow webhook URL uses HTTPS and targets a public host (SSRF guard)."""
    clean = str(url or "").strip()
    if not clean:
        raise ValueError("Empty Teams Workflow webhook URL.")
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Teams Workflow webhook URL must use https:// with a valid hostname.")
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith(".local"):
        raise ValueError("Teams Workflow webhook URL cannot target localhost or .local addresses.")
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            raise ValueError("Teams Workflow webhook URL cannot target private or link-local IPs.")
    except ValueError as exc:
        if "cannot target" in str(exc):
            raise
    return clean


def verify_teams_hmac_signature(
    secret_b64: str,
    raw_body: bytes,
    auth_header: str,
) -> bool:
    """Verify Teams Outgoing Webhook `Authorization: HMAC <base64_sha256>` in constant time."""
    if not secret_b64 or not auth_header:
        return False
    parts = auth_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "hmac":
        return False
    provided_sig = parts[1].strip()
    if not provided_sig:
        return False
    try:
        key_bytes = base64.b64decode(secret_b64.strip())
    except Exception:
        key_bytes = secret_b64.strip().encode("utf-8")
    digest = hmac.new(key_bytes, raw_body, hashlib.sha256).digest()
    expected_sig = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected_sig, provided_sig)


def _fetch_microsoft_jwks(
    http_client: Optional[httpx.Client] = None,
    tenant_id: str = "",
) -> List[Dict[str, Any]]:
    """Fetch Microsoft Bot Framework / Entra ID JWKS keys with 1-hour in-memory cache."""
    now = time.time()
    if _JWKS_CACHE["keys"] and (now - _JWKS_CACHE["fetched_at"] < _JWKS_TTL_SECONDS):
        return list(_JWKS_CACHE["keys"])

    urls = list(MICROSOFT_OPENID_CONFIG_URLS)
    if tenant_id:
        urls.insert(0, f"https://login.microsoftonline.com/{tenant_id}/v2.0/.well-known/openid-configuration")

    own_client = http_client or httpx.Client(timeout=10.0)
    keys: List[Dict[str, Any]] = []
    try:
        for meta_url in urls:
            try:
                meta_resp = retry_with_backoff(
                    lambda u=meta_url: own_client.get(u),
                    max_attempts=2,
                    base_delay=0.2,
                )
                if meta_resp.status_code != 200:
                    continue
                jwks_uri = (meta_resp.json() or {}).get("jwks_uri")
                if not jwks_uri:
                    continue
                jwks_resp = retry_with_backoff(
                    lambda u=jwks_uri: own_client.get(u),
                    max_attempts=2,
                    base_delay=0.2,
                )
                if jwks_resp.status_code == 200:
                    keys.extend((jwks_resp.json() or {}).get("keys") or [])
            except Exception:
                continue
    finally:
        if not http_client:
            own_client.close()

    if keys:
        _JWKS_CACHE["keys"] = keys
        _JWKS_CACHE["fetched_at"] = now
    return keys


def verify_teams_jwt_token(
    auth_header: str,
    *,
    app_id: str,
    tenant_id: str = "",
    allowed_tenants: Optional[set[str]] = None,
    jwks_resolver: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """
    Validate an inbound Bot Connector / Entra ID Bearer JWT:
    - Signature verification using RS256 JWKS key matching `kid`
    - Audience (`aud`) must match configured `app_id`
    - Expiry (`exp`/`nbf`) must be valid
    - Issuer (`iss`) must belong to Microsoft Bot Framework or Entra ID
    - Tenant (`tid`) checked against `tenant_id` / `allowed_tenants` if configured
    """
    if not auth_header or not auth_header.strip().lower().startswith("bearer "):
        raise TeamsAuthError("Missing Bearer token in Authorization header.")
    token = auth_header.strip().split(" ", 1)[1].strip()
    if not token or not app_id:
        raise TeamsAuthError("Teams JWT token or App ID missing.")

    try:
        unverified_header = jwt.get_unverified_header(token)
    except Exception as exc:
        raise TeamsAuthError(f"Malformed Teams JWT header: {exc}") from exc

    kid = unverified_header.get("kid")
    alg = unverified_header.get("alg") or "RS256"
    if alg not in ("RS256", "RS384", "RS512"):
        raise TeamsAuthError(f"Unsupported Teams JWT algorithm '{alg}'.")

    jwks = jwks_resolver() if jwks_resolver else _fetch_microsoft_jwks(http_client=http_client, tenant_id=tenant_id)
    if not jwks:
        raise TeamsAuthError("Unable to obtain Microsoft signing JWKS keys.")

    selected_jwk = None
    for k in jwks:
        if kid and k.get("kid") == kid:
            selected_jwk = k
            break
    if selected_jwk is None and not kid and len(jwks) == 1:
        selected_jwk = jwks[0]
    if selected_jwk is None:
        raise TeamsAuthError("No matching signing key found in Microsoft JWKS.")

    try:
        public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(selected_jwk))
        claims = jwt.decode(
            token,
            key=public_key,
            algorithms=[alg],
            audience=app_id,
            options={"require": ["exp", "iss", "aud"]},
            leeway=30,
        )
    except jwt.InvalidTokenError as exc:
        raise TeamsAuthError(f"Teams JWT verification failed: {exc}") from exc

    iss = str(claims.get("iss") or "").strip().lower()
    valid_issuer = (
        iss == "https://api.botframework.com"
        or iss.startswith("https://sts.windows.net/")
        or iss.startswith("https://login.microsoftonline.com/")
    )
    if not valid_issuer:
        raise TeamsAuthError(f"Untrusted Teams JWT issuer '{iss}'.")

    claim_tid = str(claims.get("tid") or "").strip().lower()
    if tenant_id and claim_tid and claim_tid != tenant_id.strip().lower():
        raise TeamsAuthError("Teams JWT tenant mismatch against configured TEAMS_TENANT_ID.")
    if allowed_tenants and "*" not in allowed_tenants:
        if not claim_tid or claim_tid not in allowed_tenants:
            raise TeamsAuthError("Teams JWT tenant is not on TEAMS_ALLOWED_TENANTS.")

    return claims


class TeamsAdapter(ChannelAdapter):
    """
    Microsoft Teams Activity Adapter (Microsoft 365 Agents SDK compatible).
    Remains cleanly disabled unless Teams credentials exist in `.env`.
    """

    channel_name = "teams"

    def __init__(self, client_factory: Optional[Callable[[], httpx.Client]] = None) -> None:
        self.client_factory = client_factory

    @staticmethod
    def _env(name: str, alt: str = "") -> str:
        val = (os.environ.get(name) or (os.environ.get(alt) if alt else "") or "").strip()
        if val.startswith(("your_", "placeholder_")):
            return ""
        return val

    @property
    def app_id(self) -> str:
        return self._env("TEAMS_APP_ID", "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID")

    @property
    def app_secret(self) -> str:
        return self._env("TEAMS_APP_SECRET", "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET")

    @property
    def tenant_id(self) -> str:
        return self._env("TEAMS_TENANT_ID", "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID")

    @property
    def webhook_hmac_secret(self) -> str:
        return self._env("TEAMS_WEBHOOK_HMAC_SECRET")

    @property
    def channel_webhook_url(self) -> str:
        return self._env("TEAMS_CHANNEL_WEBHOOK_URL")

    def _resolve_workflow_webhook_url(self, metadata: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Resolve a safe HTTPS Teams Workflow incoming webhook URL for async channel updates."""
        meta = metadata or {}
        channel_id = str(meta.get("channel_id") or "").strip()
        raw_map = self._env("TEAMS_CHANNEL_WEBHOOK_MAP_JSON")
        chosen = ""
        if raw_map and channel_id:
            try:
                parsed_map = json.loads(raw_map)
                if isinstance(parsed_map, dict):
                    chosen = str(parsed_map.get(channel_id) or "").strip()
            except Exception:
                logger.warning("[TeamsAdapter] Invalid TEAMS_CHANNEL_WEBHOOK_MAP_JSON; ignoring map.")
        if not chosen:
            chosen = self.channel_webhook_url
        if not chosen:
            return None
        return validate_teams_workflow_webhook_url(chosen)

    def is_configured(self) -> bool:
        """True only when Azure Bot / M365 Agents credentials or Outgoing Webhook HMAC secret exist."""
        return bool((self.app_id and self.app_secret) or self.webhook_hmac_secret)

    def allowlist(self) -> set[str]:
        return (
            parse_allowlist("TEAMS_ALLOWED_USERS")
            | parse_allowlist("TEAMS_ALLOWED_CHANNELS")
            | parse_allowlist("TEAMS_ALLOWED_TEAMS")
            | parse_allowlist("TEAMS_ALLOWED_TENANTS")
        )

    def verify_incoming_request(
        self,
        headers: Dict[str, str],
        raw_body: bytes,
        payload: Optional[Dict[str, Any]] = None,
        jwks_resolver: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Verify inbound Teams request via Bearer JWT (Bot Connector / Entra ID) or Outgoing Webhook HMAC."""
        if not self.is_configured():
            raise RuntimeError("Microsoft Teams adapter is not configured in .env.")

        lower_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        auth_header = lower_headers.get("authorization", "")

        if auth_header.lower().startswith("hmac "):
            if not self.webhook_hmac_secret:
                raise TeamsAuthError("Received HMAC webhook but TEAMS_WEBHOOK_HMAC_SECRET is not set.")
            if not verify_teams_hmac_signature(self.webhook_hmac_secret, raw_body, auth_header):
                raise TeamsAuthError("Invalid Microsoft Teams Outgoing Webhook HMAC signature.")
            return {"mode": "hmac"}

        if self.app_id:
            allowed_tenants = parse_allowlist("TEAMS_ALLOWED_TENANTS")
            http_client = self.client_factory() if self.client_factory else None
            try:
                claims = verify_teams_jwt_token(
                    auth_header,
                    app_id=self.app_id,
                    tenant_id=self.tenant_id,
                    allowed_tenants=allowed_tenants or None,
                    jwks_resolver=jwks_resolver,
                    http_client=http_client,
                )
            finally:
                if http_client and not self.client_factory:
                    http_client.close()

            # Cross-check Activity channelData.tenant.id matches verified token tid if both exist
            if isinstance(payload, dict):
                act_tid = str(((payload.get("channelData") or {}).get("tenant") or {}).get("id") or "").strip().lower()
                tok_tid = str(claims.get("tid") or "").strip().lower()
                if act_tid and tok_tid and act_tid != tok_tid:
                    raise TeamsAuthError("Activity tenant ID does not match verified JWT tid claim.")
            return {"mode": "jwt", "claims": claims}

        raise TeamsAuthError("Invalid or unsupported Authorization header for Microsoft Teams.")

    def parse_incoming(self, payload: Dict[str, Any]) -> NormalizedChannelMessage:
        """Normalize an M365 Agents / Bot Connector Activity JSON payload."""
        sender = payload.get("from") or {}
        user_name = str(sender.get("name") or payload.get("client_name") or "Teams Member").strip()
        user_id = str(sender.get("aadObjectId") or sender.get("id") or user_name).strip()

        channel_data = payload.get("channelData") or {}
        tenant_info = channel_data.get("tenant") or {}
        team_info = channel_data.get("team") or {}
        channel_info = channel_data.get("channel") or {}
        conversation = payload.get("conversation") or {}

        tenant_id = str(tenant_info.get("id") or conversation.get("tenantId") or "").strip()
        team_id = str(team_info.get("id") or "").strip()
        channel_id = str(channel_info.get("id") or "").strip()
        conv_id = str(conversation.get("id") or payload.get("thread_id") or "").strip()
        service_url = str(payload.get("serviceUrl") or "").strip()
        reply_to_id = str(payload.get("replyToId") or "").strip() or None
        msg_id = str(payload.get("id") or "").strip() or None

        raw_body = str(payload.get("text") or payload.get("message") or "")
        no_mentions = _AT_MENTION_RE.sub("", raw_body).strip()
        clean_text, original_raw, _ = normalize_message_text(no_mentions)

        raw_attachments = payload.get("attachments") or []
        attachments = [
            {
                "kind": str(a.get("contentType") or "attachment"),
                "name": str(a.get("name") or "file"),
                "content_url": str(a.get("contentUrl") or ""),
            }
            for a in raw_attachments
            if isinstance(a, dict)
        ]

        channel_ref = channel_id or team_id or conv_id
        target_project = resolve_target_project(
            channel=self.channel_name,
            channel_ref=channel_ref,
            text=clean_text,
            explicit_project=payload.get("target_project"),
        )

        # Keep ;messageid=<root_id> so separate channel posts stay distinct tickets while thread replies group together
        reply_chain_id = str((channel_data.get("replyChain") or {}).get("id") or "").strip()
        base_conv = conv_id.split(";")[0] if ";" in conv_id else conv_id
        if ";messageid=" in conv_id:
            thread_root = conv_id
        elif reply_chain_id and base_conv:
            thread_root = f"{base_conv};messageid={reply_chain_id}"
        elif reply_to_id and base_conv:
            thread_root = f"{base_conv};messageid={reply_to_id}"
        elif msg_id and base_conv:
            thread_root = f"{base_conv};messageid={msg_id}"
        else:
            thread_root = reply_to_id or conv_id or msg_id

        return NormalizedChannelMessage(
            sender_name=user_name,
            sender_id=user_id,
            sender_email=f"{re.sub(r'[^a-z0-9._-]', '.', user_name.lower())}@msteams.local",
            channel=self.channel_name,
            text=clean_text,
            raw_text=original_raw or raw_body,
            timestamp=payload.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            thread_id=thread_root or None,
            external_message_id=msg_id,
            attachments=attachments,
            target_project=target_project,
            metadata={
                "service_url": service_url,
                "conversation_id": conv_id,
                "reply_to_id": reply_to_id or msg_id,
                "tenant_id": tenant_id,
                "team_id": team_id,
                "channel_id": channel_id,
            },
        )

    def is_sender_allowed(self, message: NormalizedChannelMessage) -> bool:
        """
        Fail-closed tenant, team, channel, and user allowlist validation.
        Denies access unless at least one matching allowlist rule permits the message.
        """
        allowed_tenants = parse_allowlist("TEAMS_ALLOWED_TENANTS")
        allowed_teams = parse_allowlist("TEAMS_ALLOWED_TEAMS")
        allowed_channels = parse_allowlist("TEAMS_ALLOWED_CHANNELS")
        allowed_users = parse_allowlist("TEAMS_ALLOWED_USERS")

        if not any((allowed_tenants, allowed_teams, allowed_channels, allowed_users)):
            return False

        meta = message.metadata or {}
        tid = str(meta.get("tenant_id") or "").strip().lower()
        team_id = str(meta.get("team_id") or "").strip().lower()
        ch_id = str(meta.get("channel_id") or "").strip().lower()
        uid = str(message.sender_id or "").strip().lower()
        uname = str(message.sender_name or "").strip().lower()

        if allowed_tenants and "*" not in allowed_tenants and tid not in allowed_tenants:
            return False
        if allowed_teams and "*" not in allowed_teams and team_id not in allowed_teams:
            return False
        if allowed_channels and "*" not in allowed_channels and ch_id not in allowed_channels:
            return False
        if allowed_users and "*" not in allowed_users and uid not in allowed_users and uname not in allowed_users:
            return False
        return True

    def _acquire_access_token(self, client: httpx.Client) -> str:
        """Obtain an Entra ID / Bot Connector access token via OAuth2 client_credentials."""
        tenant = self.tenant_id or "botframework.com"
        token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        resp = retry_with_backoff(
            lambda: client.post(
                token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.app_id,
                    "client_secret": self.app_secret,
                    "scope": "https://api.botframework.com/.default",
                },
            ),
            max_attempts=3,
            base_delay=0.3,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Teams OAuth2 token request failed (HTTP {resp.status_code}).")
        tok = (resp.json() or {}).get("access_token") or ""
        if not tok:
            raise RuntimeError("Teams OAuth2 response missing access_token.")
        return str(tok)

    def _send_workflow_webhook_reply(self, safe_text: str, metadata: Optional[Dict[str, Any]] = None) -> bool:
        """Send an Adaptive Card notification via Teams Workflows Incoming Webhook URL."""
        try:
            webhook_url = self._resolve_workflow_webhook_url(metadata)
        except ValueError as exc:
            logger.warning(f"[TeamsAdapter] Rejected unsafe TEAMS_CHANNEL_WEBHOOK_URL: {redact_secrets(str(exc))}")
            return False
        if not webhook_url:
            return False

        card_payload: Dict[str, Any] = {
            "type": "message",
            "text": safe_text,
            "attachments": [
                {
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "contentUrl": None,
                    "content": {
                        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "type": "AdaptiveCard",
                        "version": "1.4",
                        "body": [
                            {
                                "type": "TextBlock",
                                "text": safe_text,
                                "wrap": True,
                            }
                        ],
                    },
                }
            ],
        }
        own_client = self.client_factory() if self.client_factory else httpx.Client(timeout=15.0)
        try:
            resp = retry_with_backoff(
                lambda: own_client.post(
                    webhook_url,
                    headers={"Content-Type": "application/json"},
                    json=card_payload,
                ),
                max_attempts=3,
                base_delay=0.3,
            )
            if resp.status_code not in (200, 201, 202):
                logger.warning(f"[TeamsAdapter] Workflow webhook reply failed (HTTP {resp.status_code})")
                return False
            return True
        except Exception as exc:
            logger.warning(f"[TeamsAdapter] Failed sending Teams workflow webhook reply: {redact_secrets(str(exc))}")
            return False
        finally:
            if not self.client_factory:
                own_client.close()

    def send_reply(
        self,
        thread_id: Optional[str],
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Send a sanitized plain-text Activity via Bot Connector when Azure Bot credentials exist,
        or fall back to `TEAMS_CHANNEL_WEBHOOK_URL` (Teams Workflows Incoming Webhook) for async
        channel updates in Outgoing Webhook mode.
        """
        safe_text = sanitize_channel_reply(text)
        if not safe_text:
            return False

        meta = metadata or {}
        service_url = str(meta.get("service_url") or "").strip().rstrip("/")
        conv_id = str(meta.get("conversation_id") or thread_id or "").strip()

        if self.app_id and self.app_secret and service_url and conv_id:
            parsed = urlparse(service_url)
            if parsed.scheme not in ("https", "http"):
                return False

            own_client = self.client_factory() if self.client_factory else httpx.Client(timeout=15.0)
            try:
                access_token = self._acquire_access_token(own_client)
                activity_payload: Dict[str, Any] = {
                    "type": "message",
                    "text": safe_text,
                }
                if meta.get("reply_to_id"):
                    activity_payload["replyToId"] = str(meta["reply_to_id"])

                post_url = f"{service_url}/v3/conversations/{conv_id}/activities"
                resp = retry_with_backoff(
                    lambda: own_client.post(
                        post_url,
                        headers={"Authorization": f"Bearer {access_token}"},
                        json=activity_payload,
                    ),
                    max_attempts=3,
                    base_delay=0.3,
                )
                if resp.status_code not in (200, 201, 202):
                    logger.warning(f"[TeamsAdapter] Reply failed (HTTP {resp.status_code})")
                    return False
                reply_id = (resp.json() or {}).get("id")
                if reply_id and isinstance(metadata, dict):
                    metadata["last_reply_message_id"] = str(reply_id)
                return True
            except Exception as exc:
                logger.warning(f"[TeamsAdapter] Failed sending Teams reply: {redact_secrets(str(exc))}")
                return False
            finally:
                if not self.client_factory:
                    own_client.close()

        if self._send_workflow_webhook_reply(safe_text, metadata=meta):
            return True

        if not (self.app_id and self.app_secret):
            logger.info(
                "[TeamsAdapter] Outbound reply skipped: neither TEAMS_APP_ID/SECRET nor TEAMS_CHANNEL_WEBHOOK_URL configured."
            )
        return False


# Backwards-compatible alias for existing imports (`from backend.support.channels.teams import TeamsAdapterStub`)
TeamsAdapterStub = TeamsAdapter
