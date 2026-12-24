"""Isolated Composio 1-Click Gmail invoice connector (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Handles read-only Composio v3.1 Gmail OAuth status, connect-link generation, and
invoice email attachment fetching, plus a deterministic 3-email sample preview.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src.ai.bill_decisions import (
    BillGatekeeperDecision,
    screen_bill_document_with_decisions,
)
from src.ai.gateway import _get_setting, _load_dotenv_values
from src.ingest.purchase_bills import (
    ALLOWED_UPLOAD_EXTS,
    ALLOWED_UPLOAD_MIMES,
    MAX_UPLOAD_BYTES,
    infer_mime_type,
)
from src.schema import (
    GmailAccountInfo,
    GmailConnectionStatus,
    GmailConnectResponse,
    GmailDisconnectResponse,
    SafeEndState,
)

logger = logging.getLogger(__name__)

DEFAULT_COMPOSIO_BASE_URL = "https://backend.composio.dev"
COMPOSIO_API_PATH = "/api/v3.1"
LEMON_AUTH_CONFIG_NAME = "Lemon Gmail Invoices"
ALLOWED_COMPOSIO_HOSTS = frozenset({"backend.composio.dev"})
ALLOWED_GMAIL_READ_TOOLS = frozenset(
    {
        "GMAIL_FETCH_EMAILS",
        "GMAIL_GET_ATTACHMENT",
        "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
        "GMAIL_GET_PROFILE",
    }
)
ALLOWED_ATTACHMENT_DOWNLOAD_SUFFIXES = (
    ".amazonaws.com",
    ".composio.dev",
    ".googleusercontent.com",
    ".r2.cloudflarestorage.com",
)
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,80}$")

GMAIL_SETUP_STEPS: tuple[str, ...] = (
    "Open Setup, then Connected Accounts, and press \"Connect Gmail\".",
    "The first time, sign in to Composio in the tab that opens and approve Lemon. It is the "
    "outside service that runs the Google sign-in, and making an account is free.",
    "Choose your Gmail account and allow access. Press \"Add another Gmail\" for each extra "
    "inbox.",
)

_SIGN_IN_ENDED = (
    "Composio, the Google sign-in service, signed Lemon out. Press \"Connect Gmail\" to approve "
    "Lemon again."
)

# The address of each inbox, so its name is asked for once. A failed look-up is tried again.
_EMAIL_RETRY_S = 60.0
_EMAIL_BY_ACCOUNT: dict[str, tuple[str, float]] = {}
_EMAIL_LOCK = threading.Lock()


@dataclass(frozen=True)
class FetchedGmailAttachment:
    """In-memory attachment payload downloaded from Gmail or demo preview."""

    gmail_message_id: str
    gmail_attachment_id: str
    sender: str
    subject: str
    received_at: str
    filename: str
    mime_type: str
    file_bytes: bytes
    account_id: str = ""
    account_label: str = ""


def screen_attachment_for_bill_gatekeeper(
    attachment: FetchedGmailAttachment,
    *,
    brand_name: str = "",
    brand_gstin: str = "",
    gateway: Any | None = None,
) -> BillGatekeeperDecision:
    """Run the calibrated bill gatekeeper on one fetched Gmail/IMAP attachment."""
    raw_text = ""
    norm_mime = (attachment.mime_type or "").split(";", 1)[0].strip().lower()
    if norm_mime in {"text/plain", "text"} and attachment.file_bytes:
        raw_text = attachment.file_bytes.decode("utf-8", errors="replace")
    return screen_bill_document_with_decisions(
        raw_text=raw_text,
        file_bytes=attachment.file_bytes,
        mime_type=attachment.mime_type,
        filename=attachment.filename,
        subject=attachment.subject,
        sender=attachment.sender,
        brand_name=brand_name,
        brand_gstin=brand_gstin,
        source_doc_id=attachment.gmail_attachment_id or attachment.filename,
        gateway=gateway,
    )


def _validate_account_id(account_id: str) -> str:
    cleaned = account_id.strip()
    if not ACCOUNT_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid Gmail connected account ID '{account_id}'. Only alphanumeric, '-' and '_' characters are allowed."
        )
    return cleaned


def _validate_composio_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_COMPOSIO_HOSTS:
        raise ValueError(
            f"Blocked non-Composio or insecure base_url '{base_url}'. Only HTTPS backend.composio.dev is allowed."
        )
    return cleaned


def _validate_safe_attachment_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError(f"Blocked insecure or invalid attachment download URL host '{host}'.")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    ):
        raise ValueError(f"Blocked private/internal attachment URL host '{host}'.")
    if host in {"localhost", "127.0.0.1", "0.0.0.0"} or not any(  # noqa: S104  # SSRF blocklist, not binding
        host.endswith(suffix) for suffix in ALLOWED_ATTACHMENT_DOWNLOAD_SUFFIXES
    ):
        raise ValueError(
            f"Blocked unapproved attachment download host '{host}'. Expected Composio/S3/Google attachment URL."
        )
    return url.strip()


def _decode_base64_bytes(raw_b64: str) -> bytes:
    cleaned = re.sub(r"\s+", "", raw_b64.strip())
    if not cleaned:
        return b""
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned += "=" * pad
    try:
        return base64.urlsafe_b64decode(cleaned)
    except (ValueError, binascii.Error):
        return base64.b64decode(cleaned)


def _collect_message_attachments(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect attachment descriptors from Composio v3 attachmentList, attachments, or payload parts."""
    raw = msg.get("attachmentList") or msg.get("attachments")
    if isinstance(raw, list) and len(raw) > 0:
        return [a for a in raw if isinstance(a, dict)]

    payload = msg.get("payload")
    if not isinstance(payload, dict):
        return []

    collected: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = [payload]
    while stack:
        part = stack.pop(0)
        parts = part.get("parts")
        if isinstance(parts, list):
            stack.extend(p for p in parts if isinstance(p, dict))
        fn = str(part.get("filename") or "").strip()
        body = part.get("body")
        att_id = (
            str(body.get("attachmentId") or body.get("attachment_id") or "").strip()
            if isinstance(body, dict)
            else ""
        )
        if fn and att_id:
            collected.append(
                {
                    "attachmentId": att_id,
                    "filename": fn,
                    "mimeType": str(part.get("mimeType") or part.get("mime_type") or ""),
                }
            )
    return collected


def _extract_email_from_account(account: dict[str, Any]) -> str:
    for key in ("email", "email_address", "account_email"):
        val = account.get(key)
        if isinstance(val, str) and "@" in val:
            return val.strip()
    for nested_key in ("data", "meta", "metadata", "connectionParams", "member"):
        nested = account.get(nested_key)
        if isinstance(nested, dict):
            for sub_key in ("email", "email_address", "userEmail", "id"):
                val = nested.get(sub_key)
                if isinstance(val, str) and "@" in val:
                    return val.strip()
    return ""


def _extract_composio_error(exc: Exception) -> str:
    """Return a concise, secret-safe error summary from a Composio HTTP or value exception."""
    detail = ""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            raw = exc.response.json()
            if isinstance(raw, dict):
                err_obj = raw.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj["message"])
                elif raw.get("message"):
                    detail = str(raw["message"])
                elif err_obj:
                    detail = str(err_obj)
        except ValueError:
            detail = exc.response.text or ""
        if not detail:
            detail = f"HTTP {exc.response.status_code}"
    else:
        detail = str(exc) or type(exc).__name__
    sanitized = re.sub(r"\b(?:ak|ck|uak|oak)_[A-Za-z0-9_*-]+", "[key]", detail)
    return " ".join(sanitized.split())[:200]


def _key_rejected(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401


class ComposioGmailClient:
    """Read-only Composio v3 Gmail connector with strict allowlists and offline preview."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        auth_config_id: str | None = None,
        user_id: str | None = None,
        base_url: str | None = None,
        env_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        self.api_key = (
            api_key
            if api_key is not None
            else _get_setting(
                "COMPOSIO_API_KEY", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        self.auth_config_id = (
            auth_config_id
            if auth_config_id is not None
            else _get_setting(
                "COMPOSIO_AUTH_CONFIG_ID", "", dotenv, explicit_env_path=explicit_env
            )
        ).strip()
        self.user_id = (
            user_id
            if user_id is not None
            else _get_setting(
                "COMPOSIO_USER_ID",
                "lemon-founder-default",
                dotenv,
                explicit_env_path=explicit_env,
            )
        ).strip() or "lemon-founder-default"
        raw_base = (
            base_url
            if base_url is not None
            else _get_setting(
                "COMPOSIO_BASE_URL",
                DEFAULT_COMPOSIO_BASE_URL,
                dotenv,
                explicit_env_path=explicit_env,
            )
        )
        self.base_url = _validate_composio_base_url(raw_base or DEFAULT_COMPOSIO_BASE_URL)
        self._transport = transport
        # Inboxes the last fetch could not read, by name.
        self.unread_inboxes: tuple[str, ...] = ()

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    def screen_attachment_for_bill_gatekeeper(
        self,
        attachment: FetchedGmailAttachment,
        *,
        brand_name: str = "",
        brand_gstin: str = "",
        gateway: Any | None = None,
    ) -> BillGatekeeperDecision:
        """Run the calibrated bill gatekeeper on one fetched Gmail/IMAP attachment."""
        return screen_attachment_for_bill_gatekeeper(
            attachment,
            brand_name=brand_name,
            brand_gstin=brand_gstin,
            gateway=gateway,
        )

    def _headers(self) -> dict[str, str]:
        # A key made for a person instead of a project has its own header.
        header = "x-user-api-key" if self.api_key.startswith("uak_") else "x-api-key"
        return {header: self.api_key, "Content-Type": "application/json"}

    def _client(self, timeout_s: float = 20.0) -> httpx.Client:
        if self._transport is not None:
            return httpx.Client(timeout=timeout_s, transport=self._transport)
        return httpx.Client(timeout=timeout_s)

    @staticmethod
    def build_invoice_query(days_back: int = 30, custom_query: str = "") -> str:
        """Build a clean read-only Gmail search query for vendor/platform invoices."""
        safe_days = max(1, min(int(days_back), 365))
        default_query = (
            f"has:attachment newer_than:{safe_days}d "
            "(filename:pdf OR filename:jpg OR filename:jpeg OR filename:png OR filename:webp) "
            '("tax invoice" OR "GST invoice" OR GSTIN OR invoice OR "debit note" OR "credit note" '
            "OR Shopify OR Meta OR Shiprocket OR Runway OR AWS) "
            '-"credit card statement" -"bank statement" -"weekly funds statement" '
            '-"securities balance" -"sanction letter" -"loan offer" -"loan agreement" '
            '-"fixed deposit" -"credit report" -"cam demand" -"prepaid meter"'
        )
        cleaned = custom_query.strip()
        if not cleaned:
            return default_query
        if ":" in cleaned:
            return cleaned
        sanitized = re.sub(r'[\r\n"]+', " ", cleaned).strip()
        if not sanitized:
            return default_query
        return f"has:attachment newer_than:{safe_days}d ({sanitized})"

    def _execute_tool(
        self,
        tool_slug: str,
        *,
        user_id: str,
        connected_account_id: str,
        arguments: dict[str, Any],
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        slug = tool_slug.strip().upper()
        if slug not in ALLOWED_GMAIL_READ_TOOLS:
            raise ValueError(
                f"Blocked non-read-only Gmail tool '{tool_slug}'. Only {sorted(ALLOWED_GMAIL_READ_TOOLS)} are allowed."
            )
        if not self.is_configured:
            raise ValueError("COMPOSIO_API_KEY is missing; cannot execute live Gmail tools.")
        payload: dict[str, Any] = {
            "user_id": user_id,
            "arguments": arguments,
        }
        if connected_account_id:
            payload["connected_account_id"] = connected_account_id
        with self._client(timeout_s=timeout_s) as client:
            resp = client.post(
                f"{self.base_url}{COMPOSIO_API_PATH}/tools/execute/{slug}",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        return data if isinstance(data, dict) else {}

    def get_connection_status(
        self,
        *,
        user_id: str | None = None,
        synced_emails_count: int = 0,
        last_sync_at: str = "",
    ) -> GmailConnectionStatus:
        """Inspect whether Composio is configured and whether this founder's Gmail is ACTIVE."""
        uid = (user_id or self.user_id).strip() or self.user_id
        if not self.is_configured:
            return GmailConnectionStatus(
                configured=False,
                connected=False,
                mode="composio_key_missing",
                user_id=uid,
                auth_config_id=self.auth_config_id,
                synced_emails_count=synced_emails_count,
                last_sync_at=last_sync_at,
                plain_english_status="Google sign-in is not set up on this computer yet.",
                setup_steps=GMAIL_SETUP_STEPS,
            )

        try:
            with self._client(timeout_s=15.0) as client:
                resp = client.get(
                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts",
                    headers=self._headers(),
                    params={
                        "user_ids": uid,
                        "toolkit_slugs": "gmail",
                        "statuses": ["ACTIVE", "EXPIRED"],
                        "limit": 50,
                    },
                )
                resp.raise_for_status()
                raw = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if _key_rejected(exc):
                return GmailConnectionStatus(
                    configured=False,
                    connected=False,
                    mode="composio_key_rejected",
                    user_id=uid,
                    synced_emails_count=synced_emails_count,
                    last_sync_at=last_sync_at,
                    plain_english_status=_SIGN_IN_ENDED,
                    setup_steps=GMAIL_SETUP_STEPS,
                )
            return GmailConnectionStatus(
                configured=True,
                connected=False,
                mode="composio_unreachable",
                user_id=uid,
                auth_config_id=self.auth_config_id,
                synced_emails_count=synced_emails_count,
                last_sync_at=last_sync_at,
                plain_english_status=(
                    "Lemon could not reach Composio, the Google sign-in service. Check your "
                    "internet connection."
                ),
                setup_steps=(),
            )

        candidates: list[dict[str, Any]] = []
        if isinstance(raw, dict):
            raw_list = raw.get("items") or raw.get("data") or []
            if isinstance(raw_list, list):
                candidates = [item for item in raw_list if isinstance(item, dict)]

        active_accounts: list[GmailAccountInfo] = []
        signed_out: dict[str, GmailAccountInfo] = {}
        seen_ids: set[str] = set()
        seen_emails: set[str] = set()
        for item in candidates:
            status = str(item.get("status", "ACTIVE")).upper()
            toolkit_obj = item.get("toolkit")
            toolkit_slug = (
                str(toolkit_obj.get("slug", "")).lower()
                if isinstance(toolkit_obj, dict)
                else str(item.get("toolkit_slug", "gmail")).lower()
            )
            if status not in {"ACTIVE", "EXPIRED"} or toolkit_slug not in {"gmail", ""}:
                continue
            acct_id = str(item.get("id") or item.get("connected_account_id") or "").strip()
            if not acct_id or acct_id in seen_ids:
                continue
            seen_ids.add(acct_id)
            alias_val = str(item.get("alias") or "").strip()
            email_addr = _extract_email_from_account(item) or (
                alias_val if "@" in alias_val else ""
            )
            if status == "EXPIRED":
                # A sign-in that was never finished also ends up expired, but has no address.
                if email_addr:
                    signed_out[email_addr.lower()] = GmailAccountInfo(
                        connected_account_id=acct_id,
                        email_address=email_addr,
                        alias=alias_val,
                        status="EXPIRED",
                    )
            else:
                email_addr = email_addr or self.email_of(acct_id, uid)
                if email_addr and email_addr.lower() in seen_emails:
                    continue  # the same inbox signed in twice is one inbox
                seen_emails.add(email_addr.lower())
                active_accounts.append(
                    GmailAccountInfo(
                        connected_account_id=acct_id,
                        email_address=email_addr,
                        alias=alias_val,
                        status="ACTIVE",
                    )
                )

        needs_sign_in = tuple(
            account for email, account in signed_out.items() if email not in seen_emails
        )
        if active_accounts:
            primary = active_accounts[0]
            if len(active_accounts) == 1:
                label = primary.email_address or primary.alias or primary.connected_account_id
                plain_msg = f"Gmail is connected ({label})."
            else:
                labels = ", ".join(
                    a.email_address or a.alias or a.connected_account_id
                    for a in active_accounts
                )
                plain_msg = (
                    f"{len(active_accounts)} Gmail inboxes are connected ({labels}). A bill that "
                    "is in two of them is saved once."
                )
            return GmailConnectionStatus(
                configured=True,
                connected=True,
                mode="live_composio",
                user_id=uid,
                connected_account_id=primary.connected_account_id,
                email_address=primary.email_address,
                connected_accounts=tuple(active_accounts),
                connected_accounts_count=len(active_accounts),
                needs_sign_in=needs_sign_in,
                auth_config_id=self.auth_config_id,
                synced_emails_count=synced_emails_count,
                last_sync_at=last_sync_at,
                plain_english_status=plain_msg,
                setup_steps=(),
            )

        return GmailConnectionStatus(
            configured=True,
            connected=False,
            mode="not_connected",
            user_id=uid,
            auth_config_id=self.auth_config_id,
            synced_emails_count=synced_emails_count,
            last_sync_at=last_sync_at,
            plain_english_status=(
                "Google signed Lemon out of your inbox. Press \"Connect Gmail\" to sign in again."
                if needs_sign_in
                else "Google sign-in is ready. Press \"Connect Gmail\" to sign in."
            ),
            needs_sign_in=needs_sign_in,
            setup_steps=(),
        )

    def email_of(self, account_id: str, user_id: str = "") -> str:
        """The address of a connected inbox, or "" when Gmail does not say it right now."""
        with _EMAIL_LOCK:
            known, asked_at = _EMAIL_BY_ACCOUNT.get(account_id, ("", 0.0))
        if known or (asked_at and time.monotonic() - asked_at < _EMAIL_RETRY_S):
            return known
        email = ""
        try:
            answer = self._execute_tool(
                "GMAIL_GET_PROFILE",
                user_id=user_id or self.user_id,
                connected_account_id=account_id,
                arguments={"user_id": "me"},
                timeout_s=8.0,
            )
            data = answer.get("data")
            for place in (data, data.get("response_data") if isinstance(data, dict) else None):
                found = place.get("emailAddress") if isinstance(place, dict) else ""
                if isinstance(found, str) and "@" in found:
                    email = found.strip()
                    break
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("Gmail address look-up failed: %s", type(exc).__name__)
        with _EMAIL_LOCK:
            _EMAIL_BY_ACCOUNT[account_id] = (email, time.monotonic())
        if email:
            self._name_account(account_id, email)
        return email

    def _name_account(self, account_id: str, email: str) -> None:
        """Label the connection with its address, so it is known even after a sign-out."""
        try:
            with self._client(timeout_s=8.0) as client:
                client.patch(
                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts/{account_id}",
                    headers=self._headers(),
                    json={"alias": email},
                ).raise_for_status()
        except httpx.HTTPError as exc:
            logger.debug("Gmail label was not saved: %s", type(exc).__name__)

    def account_state(self, connected_account_id: str) -> str:
        """ACTIVE once the founder has finished the Google sign-in; "" when it is not known."""
        clean_id = _validate_account_id(connected_account_id)
        try:
            with self._client(timeout_s=10.0) as client:
                resp = client.get(
                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts/{clean_id}",
                    headers=self._headers(),
                )
                resp.raise_for_status()
                raw = resp.json()
        except (httpx.HTTPError, ValueError):
            return ""
        return str(raw.get("status") or "").upper() if isinstance(raw, dict) else ""

    def ensure_gmail_auth_config(self) -> str:
        """Return configured Gmail auth_config_id, or find/create a Composio-managed Gmail config."""
        if self.auth_config_id:
            return self.auth_config_id
        if not self.is_configured:
            raise ValueError("COMPOSIO_API_KEY is missing.")

        with self._client(timeout_s=15.0) as client:
            list_resp = client.get(
                f"{self.base_url}{COMPOSIO_API_PATH}/auth_configs",
                headers=self._headers(),
                params={"toolkit_slug": "gmail"},
            )
            list_resp.raise_for_status()
            raw_list = list_resp.json()
            items = []
            if isinstance(raw_list, dict):
                raw_items = raw_list.get("items") or raw_list.get("data") or []
                if isinstance(raw_items, list):
                    items = [x for x in raw_items if isinstance(x, dict)]
            # Lemon's own entry comes first; another one in the account may ask for other access.
            items.sort(key=lambda item: item.get("name") != LEMON_AUTH_CONFIG_NAME)
            for item in items:
                cfg_id = str(item.get("id", "")).strip()
                if cfg_id and str(item.get("status") or "ENABLED").upper() == "ENABLED":
                    self.auth_config_id = cfg_id
                    return cfg_id

            create_resp = client.post(
                f"{self.base_url}{COMPOSIO_API_PATH}/auth_configs",
                headers=self._headers(),
                json={
                    "toolkit": {"slug": "gmail"},
                    "auth_config": {
                        "type": "use_composio_managed_auth",
                        "name": LEMON_AUTH_CONFIG_NAME,
                    },
                },
            )
            create_resp.raise_for_status()
            created = create_resp.json()
            if isinstance(created, dict):
                cfg_id = str(
                    created.get("id")
                    or (created.get("auth_config") or {}).get("id")
                    or ""
                ).strip()
                if cfg_id:
                    self.auth_config_id = cfg_id
                    return cfg_id

        raise ValueError("Composio did not return an auth_config_id for Gmail.")

    def create_connect_link(
        self,
        *,
        user_id: str | None = None,
        callback_url: str = "",
        alias: str = "",
    ) -> GmailConnectResponse:
        """Make the Google sign-in link. Every call can add one more inbox."""
        uid = (user_id or self.user_id).strip() or self.user_id
        if not self.is_configured:
            return GmailConnectResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                mode="composio_key_missing",
                plain_english_message=(
                    "Lemon is not signed in to Composio yet. Press \"Connect Gmail\" in Setup, "
                    "Connected Accounts."
                ),
                setup_steps=GMAIL_SETUP_STEPS,
            )

        clean_alias = re.sub(r"[^A-Za-z0-9_-]+", "-", alias.strip()).strip("-")[:48]
        try:
            auth_cfg = self.ensure_gmail_auth_config()
            with self._client(timeout_s=20.0) as client:
                taken_aliases: set[str] = set()
                try:
                    resp_list = client.get(
                        f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts",
                        headers=self._headers(),
                        params={"user_ids": uid, "toolkit_slugs": "gmail"},
                    )
                    resp_list.raise_for_status()
                    raw_list = resp_list.json()
                    existing_items = (
                        raw_list.get("items") or raw_list.get("data") or []
                        if isinstance(raw_list, dict)
                        else []
                    )
                    for it in existing_items:
                        if not isinstance(it, dict):
                            continue
                        acct_id = str(it.get("id") or it.get("connected_account_id") or "").strip()
                        st = str(it.get("status") or "").upper()
                        it_alias = str(it.get("alias") or "").strip()
                        if (
                            clean_alias
                            and it_alias.lower() == clean_alias.lower()
                            and st in {"INITIATED", "EXPIRED", "FAILED"}
                            and acct_id
                        ):
                            try:
                                client.delete(
                                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts/{acct_id}",
                                    headers=self._headers(),
                                )
                                continue
                            except httpx.HTTPError:
                                pass
                        if it_alias:
                            taken_aliases.add(it_alias.lower())
                except (httpx.HTTPError, ValueError):
                    pass

                if clean_alias and clean_alias.lower() in taken_aliases:
                    base = clean_alias[:42].rstrip("-") or "gmail"
                    suffix = 2
                    while f"{base}-{suffix}".lower() in taken_aliases:
                        suffix += 1
                    clean_alias = f"{base}-{suffix}"

                body: dict[str, Any] = {
                    "auth_config_id": auth_cfg,
                    "user_id": uid,
                }
                if callback_url.strip():
                    body["callback_url"] = callback_url.strip()
                if clean_alias:
                    body["alias"] = clean_alias

                resp = client.post(
                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts/link",
                    headers=self._headers(),
                    json=body,
                )
                resp.raise_for_status()
                data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if _key_rejected(exc):
                return GmailConnectResponse(
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    mode="composio_key_rejected",
                    plain_english_message=_SIGN_IN_ENDED,
                    setup_steps=GMAIL_SETUP_STEPS,
                )
            err_msg = _extract_composio_error(exc)
            return GmailConnectResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                mode="composio_error",
                plain_english_message=(
                    "Lemon could not open the Google sign-in. Try again in a few minutes. "
                    f"Composio said: {err_msg}"
                ),
                setup_steps=GMAIL_SETUP_STEPS,
            )

        redirect_url = str(data.get("redirect_url") or data.get("redirectUrl") or "").strip()
        if not redirect_url:
            return GmailConnectResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                mode="composio_error",
                plain_english_message=(
                    "Composio, the Google sign-in service, sent no sign-in link. Check the Gmail "
                    "entry in your account at app.composio.dev."
                ),
                setup_steps=GMAIL_SETUP_STEPS,
            )

        return GmailConnectResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            mode="live_composio",
            redirect_url=redirect_url,
            connected_account_id=str(data.get("connected_account_id") or ""),
            expires_at=str(data.get("expires_at") or ""),
            auth_config_id=auth_cfg,
            plain_english_message=(
                "Choose your Gmail account and allow access. Then come back to Lemon."
            ),
            setup_steps=(),
        )

    def disconnect_account(self, connected_account_id: str) -> GmailDisconnectResponse:
        """Disconnect and revoke a specific Gmail connected account in Composio."""
        clean_id = _validate_account_id(connected_account_id)
        if not self.is_configured:
            return GmailDisconnectResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                connected_account_id=clean_id,
                disconnected=False,
                plain_english_message="Google sign-in is not set up, so no inbox is connected.",
            )
        try:
            with self._client(timeout_s=15.0) as client:
                for account_id in (clean_id, *self._same_inbox(client, clean_id)):
                    resp = client.delete(
                        f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts/{account_id}",
                        headers=self._headers(),
                        params={"revoke_on_delete": "true"},
                    )
                    resp.raise_for_status()
        except httpx.HTTPError:
            return GmailDisconnectResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                connected_account_id=clean_id,
                disconnected=False,
                plain_english_message=(
                    "Lemon could not disconnect this inbox. Try again in a few minutes."
                ),
            )
        return GmailDisconnectResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            connected_account_id=clean_id,
            disconnected=True,
            plain_english_message="The inbox is disconnected. The bills you saved stay in Lemon.",
        )

    def _same_inbox(self, client: httpx.Client, account_id: str) -> list[str]:
        """Other connections to the inbox being disconnected, so it does not come back."""
        with _EMAIL_LOCK:
            email = _EMAIL_BY_ACCOUNT.get(account_id, ("", 0.0))[0].lower()
            if not email:
                return []
            twins = {
                other
                for other, (address, _asked_at) in _EMAIL_BY_ACCOUNT.items()
                if other != account_id and address.lower() == email
            }
        if not twins:
            return []
        try:
            resp = client.get(
                f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts",
                headers=self._headers(),
                params={"user_ids": self.user_id, "toolkit_slugs": "gmail", "limit": 50},
            )
            resp.raise_for_status()
            listed = resp.json().get("items") or []
        except (httpx.HTTPError, ValueError, AttributeError):
            return []
        return [str(item["id"]) for item in listed if item.get("id") in twins]

    def disconnect_all(self) -> bool:
        """Disconnect every inbox of this founder. False when one of them is still connected."""
        if not self.is_configured:
            return True
        status = self.get_connection_status()
        if status.mode == "composio_unreachable":
            return False
        accounts = (*status.connected_accounts, *status.needs_sign_in)
        results = [self.disconnect_account(item.connected_account_id) for item in accounts]
        return all(result.disconnected for result in results)

    @staticmethod
    def fetch_demo_invoice_attachments() -> list[FetchedGmailAttachment]:
        """Return 4 D2C vendor invoice emails across 2 Gmail inboxes (with 1 CC duplicate)."""
        bill_1 = "\n".join(
            [
                "Vendor: Arvind Textile Mills Ltd",
                "Vendor GSTIN: 27AABCA4410R1ZK",
                "Invoice No: AT/2627/441",
                "Invoice Date: 2026-12-11",
                "HSN: 600622",
                "Description: Combed Cotton Terry Knitted Fabric (B2B Mill Dispatch)",
                "Taxable Value: 16000.00",
                "CGST: 400.00",
                "SGST: 400.00",
                "Total: 16800.00",
            ]
        ).encode("utf-8")
        bill_2 = "\n".join(
            [
                "Vendor: Shopify International Limited",
                "Invoice No: SHP-GMAIL-2612",
                "Invoice Date: 2026-12-12",
                "SAC: 998315",
                "Currency: USD",
                "USD Amount: 49.00",
                "Description: Shopify Monthly Store Subscription & App Add-on (Foreign SaaS RCM)",
                "Total: 4165.00",
            ]
        ).encode("utf-8")
        bill_3 = "\n".join(
            [
                "Vendor: Spice Garden Restaurant & Cafe",
                "Vendor GSTIN: 27AABCG5544H1ZM",
                "Invoice No: SG/2627/808",
                "Invoice Date: 2026-12-12",
                "SAC: 996331",
                "Description: Team Launch Celebration Dinner & Beverages",
                "Taxable Value: 2000.00",
                "CGST: 50.00",
                "SGST: 50.00",
                "Total: 2100.00",
            ]
        ).encode("utf-8")
        return [
            FetchedGmailAttachment(
                gmail_message_id="gmail-demo-msg-01",
                gmail_attachment_id="att-01",
                sender="billing@arvindtextiles.in",
                subject="Tax Invoice AT/2627/441 - Cotton Terry Fabric",
                received_at="2026-12-11T11:20:00Z",
                filename="Arvind_Textiles_AT2627441.txt",
                mime_type="text/plain",
                file_bytes=bill_1,
                account_id="demo-acc-accounts",
                account_label="accounts@lemonapparel.in",
            ),
            FetchedGmailAttachment(
                gmail_message_id="gmail-demo-msg-02",
                gmail_attachment_id="att-02",
                sender="billing@shopify.com",
                subject="Your Shopify Invoice #SHP-GMAIL-2612",
                received_at="2026-12-12T07:05:00Z",
                filename="Shopify_Invoice_Dec2026.txt",
                mime_type="text/plain",
                file_bytes=bill_2,
                account_id="demo-acc-founder",
                account_label="founder@lemonapparel.in",
            ),
            FetchedGmailAttachment(
                gmail_message_id="gmail-demo-msg-03",
                gmail_attachment_id="att-03",
                sender="receipts@spicegarden.in",
                subject="Invoice SG/2627/808 - Team Launch Dinner",
                received_at="2026-12-12T21:45:00Z",
                filename="Team_Launch_Dinner_Receipt.txt",
                mime_type="text/plain",
                file_bytes=bill_3,
                account_id="demo-acc-founder",
                account_label="founder@lemonapparel.in",
            ),
            FetchedGmailAttachment(
                gmail_message_id="gmail-demo-msg-04",
                gmail_attachment_id="att-04",
                sender="billing@arvindtextiles.in",
                subject="Fwd: Tax Invoice AT/2627/441 - Cotton Terry Fabric (CC)",
                received_at="2026-12-11T11:22:00Z",
                filename="Arvind_Textiles_AT2627441_Copy.txt",
                mime_type="text/plain",
                file_bytes=bill_1,
                account_id="demo-acc-founder",
                account_label="founder@lemonapparel.in",
            ),
        ]

    def _download_attachment_bytes(
        self,
        *,
        user_id: str,
        connected_account_id: str,
        message_id: str,
        attachment_id: str,
        filename: str = "",
    ) -> bytes:
        res = self._execute_tool(
            "GMAIL_GET_ATTACHMENT",
            user_id=user_id,
            connected_account_id=connected_account_id,
            arguments={
                "message_id": message_id,
                "attachment_id": attachment_id,
                "file_name": filename or "attachment.bin",
            },
        )
        if res.get("successful") is False:
            return b""
        raw_data_obj = res.get("data")
        data_obj: Any = raw_data_obj if isinstance(raw_data_obj, dict) else res
        if not isinstance(data_obj, dict):
            return b""
        data: dict[str, Any] = data_obj
        raw_file_obj = data.get("file")
        file_obj: dict[str, Any] = raw_file_obj if isinstance(raw_file_obj, dict) else {}
        s3url = str(
            file_obj.get("s3url")
            or file_obj.get("file_url")
            or file_obj.get("url")
            or data.get("s3url")
            or data.get("file_url")
            or data.get("url")
            or ""
        ).strip()
        if s3url:
            safe_url = _validate_safe_attachment_url(s3url)
            with self._client(timeout_s=20.0) as client:
                dl = client.get(safe_url)
                dl.raise_for_status()
                content = dl.content
            if len(content) > MAX_UPLOAD_BYTES:
                raise ValueError("Gmail attachment exceeds 10 MB upload limit.")
            return content

        for container in (file_obj, data):
            for key in ("base64", "data", "content"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    decoded = _decode_base64_bytes(val)
                    if len(decoded) > MAX_UPLOAD_BYTES:
                        raise ValueError("Gmail attachment exceeds 10 MB upload limit.")
                    return decoded
        return b""

    def fetch_invoice_attachments(
        self,
        *,
        user_id: str | None = None,
        days_back: int = 30,
        max_emails: int = 15,
        custom_query: str = "",
        connected_account_ids: list[str] | None = None,
        demo_mode: bool = False,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[
        str,
        str,
        int,
        int,
        list[FetchedGmailAttachment],
        list[tuple[str, str, str, str, str, str]],
    ]:
        """Fetch invoice attachments across one or multiple Gmail accounts (live or demo preview)."""
        def _emit(step_id: str, status: str, title: str, detail: str = "") -> None:
            if on_progress is not None:
                on_progress(
                    {
                        "type": "step",
                        "id": step_id,
                        "status": status,
                        "title": title,
                        "detail": detail,
                    }
                )

        query_used = self.build_invoice_query(days_back=days_back, custom_query=custom_query)
        selected_filter = {
            cid.strip() for cid in (connected_account_ids or []) if cid.strip()
        }
        if demo_mode:
            demo_atts = self.fetch_demo_invoice_attachments()
            if selected_filter:
                demo_atts = [a for a in demo_atts if a.account_id in selected_filter]
            accounts_synced = len({a.account_id for a in demo_atts})
            return (
                "demo_preview",
                query_used,
                accounts_synced,
                len(demo_atts),
                demo_atts,
                [],
            )

        uid = (user_id or self.user_id).strip() or self.user_id
        _emit("check_inboxes", "running", "Checking your Gmail inboxes", "")
        status = self.get_connection_status(user_id=uid)
        if not status.configured:
            raise ValueError("COMPOSIO_API_KEY_MISSING")
        if not status.connected or not status.connected_accounts:
            raise ValueError("GMAIL_NOT_CONNECTED")

        target_accounts = list(status.connected_accounts)
        if selected_filter:
            target_accounts = [
                a for a in target_accounts if a.connected_account_id in selected_filter
            ]
            if not target_accounts:
                raise ValueError("GMAIL_ACCOUNT_NOT_FOUND")

        _emit(
            "check_inboxes",
            "done",
            f"Gmail inboxes connected: {len(target_accounts)}",
            ", ".join(a.email_address or a.alias or a.connected_account_id for a in target_accounts),
        )

        attachments: list[FetchedGmailAttachment] = []
        skipped_unsupported: list[tuple[str, str, str, str, str, str]] = []
        total_emails_scanned = 0
        unread: list[str] = []
        self.unread_inboxes = ()

        for acct in target_accounts:
            acct_label = (
                acct.email_address or acct.alias or acct.connected_account_id
            )
            _emit(
                f"search_{acct.connected_account_id}",
                "running",
                f"Searching {acct_label}",
                f"Looking through the last {max(1, min(int(days_back), 365))} days",
            )
            try:
                fetch_res = self._execute_tool(
                    "GMAIL_FETCH_EMAILS",
                    user_id=uid,
                    connected_account_id=acct.connected_account_id,
                    arguments={
                        "query": query_used,
                        "max_results": max(1, min(int(max_emails), 25)),
                        "include_payload": True,
                    },
                )
                if fetch_res.get("successful") is False:
                    raise RuntimeError(str(fetch_res.get("error") or "GMAIL_FETCH_FAILED"))
            except (httpx.HTTPError, RuntimeError):
                unread.append(acct_label)
                # One inbox that cannot be read must not hide the bills in the others.
                if len(unread) == len(target_accounts):
                    raise
                _emit(
                    f"search_{acct.connected_account_id}",
                    "warning",
                    f"Could not read {acct_label}",
                    "Sign in to it again in Setup, Connected Accounts",
                )
                continue
            data = fetch_res.get("data") if isinstance(fetch_res.get("data"), dict) else fetch_res
            messages: list[dict[str, Any]] = []
            if isinstance(data, dict):
                raw_msgs = data.get("messages") or data.get("items") or []
                if isinstance(raw_msgs, list):
                    messages = [m for m in raw_msgs if isinstance(m, dict)]

            total_emails_scanned += len(messages)
            _emit(
                f"search_{acct.connected_account_id}",
                "done",
                f"Searched {acct_label}",
                f"Emails found: {len(messages)}",
            )

            for msg in messages:
                msg_id = str(msg.get("messageId") or msg.get("id") or "").strip()
                sender = str(msg.get("sender") or msg.get("from") or "Unknown sender").strip()
                subject = str(msg.get("subject") or "(No Subject)").strip()
                received_at = str(msg.get("messageTimestamp") or msg.get("date") or "").strip()
                att_list = _collect_message_attachments(msg)
                for att in att_list:
                    if not isinstance(att, dict):
                        continue
                    att_id = str(att.get("attachmentId") or att.get("id") or "").strip()
                    filename = str(att.get("filename") or att.get("name") or "attachment").strip()
                    raw_mime = str(att.get("mimeType") or att.get("mime_type") or "").strip()
                    mime_type = infer_mime_type(filename, raw_mime)
                    ext = Path(filename).suffix.lower()
                    if not msg_id or not att_id:
                        continue
                    if (ext and ext not in ALLOWED_UPLOAD_EXTS) or (
                        mime_type not in ALLOWED_UPLOAD_MIMES
                    ):
                        _emit(
                            f"dl_{msg_id}_{att_id}",
                            "skipped",
                            f"Left out {filename}",
                            "Lemon reads PDF, photo and text files",
                        )
                        skipped_unsupported.append(
                            (msg_id, att_id, sender, subject, filename, acct_label)
                        )
                        continue

                    _emit(
                        f"dl_{msg_id}_{att_id}",
                        "running",
                        f"Downloading {filename}",
                        f"From {sender}",
                    )
                    raw_inline = att.get("base64") or att.get("data")
                    if isinstance(raw_inline, str) and raw_inline.strip():
                        file_bytes = _decode_base64_bytes(raw_inline)
                    else:
                        try:
                            file_bytes = self._download_attachment_bytes(
                                user_id=uid,
                                connected_account_id=acct.connected_account_id,
                                message_id=msg_id,
                                attachment_id=att_id,
                                filename=filename,
                            )
                        except httpx.HTTPError:
                            _emit(
                                f"dl_{msg_id}_{att_id}",
                                "skipped",
                                f"Could not download {filename}",
                                "Try again in a few minutes",
                            )
                            skipped_unsupported.append(
                                (msg_id, att_id, sender, subject, filename, acct_label)
                            )
                            continue
                    if not file_bytes or len(file_bytes) > MAX_UPLOAD_BYTES:
                        _emit(
                            f"dl_{msg_id}_{att_id}",
                            "skipped",
                            f"Left out {filename}",
                            "The file is empty or larger than 10 MB",
                        )
                        skipped_unsupported.append(
                            (msg_id, att_id, sender, subject, filename, acct_label)
                        )
                        continue

                    _emit(
                        f"dl_{msg_id}_{att_id}",
                        "done",
                        f"Downloaded {filename}",
                        f"From {sender}",
                    )

                    attachments.append(
                        FetchedGmailAttachment(
                            gmail_message_id=msg_id,
                            gmail_attachment_id=att_id,
                            sender=sender,
                            subject=subject,
                            received_at=received_at,
                            filename=filename,
                            mime_type=mime_type,
                            file_bytes=file_bytes,
                            account_id=acct.connected_account_id,
                            account_label=acct_label,
                        )
                    )

        self.unread_inboxes = tuple(unread)
        return (
            "live_composio",
            query_used,
            len(target_accounts) - len(unread),
            total_emails_scanned,
            attachments,
            skipped_unsupported,
        )
