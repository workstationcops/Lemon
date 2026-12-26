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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, timedelta
from itertools import repeat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from src import secrets as secret_store
from src.ai.bill_decisions import (
    BillGatekeeperDecision,
    email_holds_no_bill,
    screen_bill_document_with_decisions,
)
from src.ai.gateway import AIGateway, _get_setting, _load_dotenv_values
from src.ingest.document_gate import (
    NOT_A_BILL_TERMS,
    is_small_picture,
    names_a_bill,
    why_not_a_bill,
)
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
from src.schemas.gmail import DEFAULT_MAX_EMAILS, MAX_EMAILS_LIMIT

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
GMAIL_PAGE_SIZE = 25
DOWNLOADS_AT_ONCE = 8
CHECKS_AT_ONCE = 4
# Bills of a month are often emailed early in the next one.
ARRIVAL_DAYS = 10
_FILE_TYPES = "(filename:pdf OR filename:jpg OR filename:jpeg OR filename:png OR filename:webp)"
# A platform's name alone brings its newsletters, payout notes and tracking mails.
_BILL_WORDS = (
    '("tax invoice" OR "GST invoice" OR GSTIN OR invoice OR "debit note" OR "credit note" OR '
    "((Shopify OR Meta OR Shiprocket OR Razorpay OR AWS) "
    "(invoice OR billing OR statement OR receipt)))"
)
_NO_NOISE = "-category:promotions -category:social -category:forums -in:spam -in:trash"
_DATE_WORD_RE = re.compile(r"\b(?:after|before|newer|older|newer_than|older_than):", re.IGNORECASE)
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


class FileTooLargeError(ValueError):
    """One attachment is over the upload limit."""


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
    snippet: str = ""  # the first words of the email


def mail_days(bill_dates: tuple[date, date]) -> tuple[date, date]:
    """The first day to search, and the day to stop before, for bills dated in this window.

    It starts a day early: Gmail counts days in US Pacific time, so an email from the morning of
    the 1st in India belongs to the day before. The date on the bill decides in the end.
    """
    first, last = bill_dates
    return first - timedelta(days=1), last + timedelta(days=ARRIVAL_DAYS + 1)


def search_words(days_back: int, bill_dates: tuple[date, date] | None) -> str:
    """Which emails are searched, for the progress list."""
    if bill_dates is None:
        return f"Looking through the last {max(1, min(int(days_back), 365))} days"
    first, stop = mail_days(bill_dates)
    last = stop - timedelta(days=1)
    return f"Emails from {first.day} {first:%b %Y} to {last.day} {last:%b %Y}"


def keep_likely_bills(
    files: list[FetchedGmailAttachment], gateway: AIGateway | None
) -> tuple[list[FetchedGmailAttachment], list[tuple[FetchedGmailAttachment, str]]]:
    """Split files by the words of their email: worth reading, or left out and why.

    Free rules first. An email they are unsure about goes to the decision model, words only.
    """
    reasons = {
        file: why_not_a_bill(
            sender=file.sender, subject=file.subject, snippet=file.snippet, filename=file.filename
        )
        for file in files
    }
    unsure: dict[str, list[FetchedGmailAttachment]] = {}
    if gateway is not None and not gateway.offline_mode:
        for file, reason in reasons.items():
            if not reason and not names_a_bill(file.subject, file.filename):
                unsure.setdefault(file.gmail_message_id, []).append(file)

    def _refused(group: list[FetchedGmailAttachment]) -> bool:
        return email_holds_no_bill(
            gateway,
            sender=group[0].sender,
            subject=group[0].subject,
            snippet=group[0].snippet,
            filenames=tuple(file.filename for file in group),
        )

    if unsure:
        with ThreadPoolExecutor(max_workers=CHECKS_AT_ONCE) as pool:
            for group, refused in zip(
                unsure.values(), pool.map(_refused, unsure.values()), strict=True
            ):
                if refused:
                    reasons.update(dict.fromkeys(group, "The email does not look like it has a bill"))
    return (
        [file for file, reason in reasons.items() if not reason],
        [(file, reason) for file, reason in reasons.items() if reason],
    )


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


def _is_embedded(part: dict[str, Any]) -> bool:
    """True when the file is shown inside the text of the email instead of being attached."""
    headers = part.get("headers")
    for header in headers if isinstance(headers, list) else ():
        if not isinstance(header, dict):
            continue
        name = str(header.get("name") or "").strip().lower()
        value = str(header.get("value") or "").strip().lower()
        if name == "content-id" or (name == "content-disposition" and value.startswith("inline")):
            return True
    return False


def _first_words(msg: dict[str, Any]) -> str:
    """The first words of an email, from whichever field Composio put them in."""
    preview = msg.get("preview")
    for words in (
        msg.get("snippet"),
        preview.get("body") if isinstance(preview, dict) else None,
        msg.get("messageText"),
    ):
        if isinstance(words, str) and words.strip():
            return " ".join(words[:2000].split())[:500]
    return ""


def _collect_message_attachments(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """The files of one email. The email's own parts add the size and "embedded" to Composio's list."""
    parts = _payload_files(msg)
    raw = msg.get("attachmentList") or msg.get("attachments")
    if not isinstance(raw, list) or not raw:
        return parts
    by_id = {str(part["attachmentId"]): part for part in parts}
    by_name = {str(part["filename"]): part for part in parts}
    return [
        {
            **(
                by_id.get(str(item.get("attachmentId") or item.get("id") or ""))
                or by_name.get(str(item.get("filename") or item.get("name") or ""))
                or {}
            ),
            **item,
        }
        for item in raw
        if isinstance(item, dict)
    ]


def _payload_files(msg: dict[str, Any]) -> list[dict[str, Any]]:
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
                    "size": body.get("size") if isinstance(body, dict) else None,
                    "embedded": _is_embedded(part),
                }
            )
    return collected


def _extract_user_id_from_account(account: dict[str, Any]) -> str:
    keys = ("user_id", "userId", "entity_id", "entityId")
    for key in keys:
        val = account.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("data", "meta", "metadata", "member"):
        nested = account.get(nested_key)
        if isinstance(nested, dict):
            for key in keys:
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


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
        self._explicit_env = explicit_env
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
        saved_uid = (
            user_id
            if user_id is not None
            else _get_setting(
                "COMPOSIO_USER_ID",
                "",
                dotenv,
                explicit_env_path=explicit_env,
            )
        ).strip()
        self._has_saved_user_id = bool(saved_uid)
        self.user_id = saved_uid or "lemon-founder-default"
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
        # What the last fetch left behind: inboxes it could not read, inboxes with more emails
        # than it looks at in one go, and the logos and icons it did not download.
        self.unread_inboxes: tuple[str, ...] = ()
        self.unfinished_inboxes: tuple[str, ...] = ()
        self.pictures_left_out = 0
        # Files whose email showed that they are no bills, and why. They are not downloaded.
        self.left_out: list[tuple[FetchedGmailAttachment, str]] = []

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
    def build_invoice_query(
        days_back: int = 30,
        custom_query: str = "",
        bill_dates: tuple[date, date] | None = None,
    ) -> str:
        """The read-only Gmail search for bills, of the last days or of exact bill dates."""
        if bill_dates is None:
            when = f"newer_than:{max(1, min(int(days_back), 365))}d"
        else:
            first, stop = mail_days(bill_dates)
            when = f"after:{first:%Y/%m/%d} before:{stop:%Y/%m/%d}"
        cleaned = custom_query.strip()
        if ":" in cleaned:
            # The founder's own Gmail search stays as typed. Only the dates asked for are added.
            has_dates = bill_dates is None or _DATE_WORD_RE.search(cleaned)
            return cleaned if has_dates else f"{cleaned} {when}"
        named = re.sub(r'[\r\n"]+', " ", cleaned).strip()
        if named:
            return f"has:attachment {when} ({named}) {_NO_NOISE}"
        not_bills = " ".join(f'-"{term}"' for term in NOT_A_BILL_TERMS)
        return f"has:attachment {when} {_FILE_TYPES} {_BILL_WORDS} {_NO_NOISE} {not_bills}"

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

    def _fetch_connected_accounts(
        self, client: httpx.Client, params: dict[str, Any]
    ) -> dict[str, Any]:
        """GET connected_accounts with one quick retry on transient network/5xx/429 blips."""
        retry_statuses = {429, 500, 502, 503, 504}
        for attempt in range(2):
            try:
                resp = client.get(
                    f"{self.base_url}{COMPOSIO_API_PATH}/connected_accounts",
                    headers=self._headers(),
                    params=params,
                )
            except httpx.TransportError:
                if attempt == 0:
                    time.sleep(0.25)
                    continue
                raise
            if resp.status_code in retry_statuses and attempt == 0:
                time.sleep(0.25)
                continue
            resp.raise_for_status()
            raw = resp.json()
            return raw if isinstance(raw, dict) else {}
        return {}

    def _remember_auth_config(self, cfg_id: str) -> None:
        if not self._explicit_env:
            try:
                secret_store.set_config_value("COMPOSIO_AUTH_CONFIG_ID", cfg_id)
            except (OSError, ValueError) as exc:
                logger.debug(
                    "Could not save COMPOSIO_AUTH_CONFIG_ID: %s", type(exc).__name__
                )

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
                raw = self._fetch_connected_accounts(
                    client,
                    {
                        "user_ids": uid,
                        "toolkit_slugs": "gmail",
                        "statuses": ["ACTIVE", "EXPIRED"],
                        "limit": 50,
                    },
                )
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

        if (
            not candidates
            and user_id is None
            and not self._has_saved_user_id
            and not self._explicit_env
        ):
            try:
                with self._client(timeout_s=15.0) as client:
                    fallback_raw = self._fetch_connected_accounts(
                        client,
                        {
                            "toolkit_slugs": "gmail",
                            "statuses": ["ACTIVE", "EXPIRED"],
                            "limit": 50,
                        },
                    )
            except (httpx.HTTPError, ValueError):
                fallback_raw = {}
            fallback_items = (
                fallback_raw.get("items") or fallback_raw.get("data") or []
                if isinstance(fallback_raw, dict)
                else []
            )
            gmail_items = [
                item
                for item in fallback_items
                if isinstance(item, dict)
                and (
                    str(item["toolkit"].get("slug", "")).lower()
                    if isinstance(item.get("toolkit"), dict)
                    else str(item.get("toolkit_slug", "gmail")).lower()
                )
                in {"gmail", ""}
            ]
            active_uids = list(
                dict.fromkeys(
                    found
                    for item in gmail_items
                    if str(item.get("status", "ACTIVE")).upper() == "ACTIVE"
                    and (found := _extract_user_id_from_account(item))
                )
            )
            lemon_uids = [candidate for candidate in active_uids if candidate.startswith("lemon-")]
            discovered_uid = ""
            if len(lemon_uids) == 1:
                discovered_uid = lemon_uids[0]
            elif len(active_uids) == 1:
                discovered_uid = active_uids[0]
            if discovered_uid:
                uid = discovered_uid
                self.user_id = discovered_uid
                self._has_saved_user_id = True
                try:
                    secret_store.set_config_value("COMPOSIO_USER_ID", discovered_uid)
                except (OSError, ValueError) as exc:
                    logger.debug(
                        "Could not save recovered COMPOSIO_USER_ID: %s", type(exc).__name__
                    )
                candidates = [
                    item
                    for item in gmail_items
                    if not _extract_user_id_from_account(item)
                    or _extract_user_id_from_account(item) == discovered_uid
                ]
            elif gmail_items and not any(
                _extract_user_id_from_account(item) for item in gmail_items
            ):
                candidates = gmail_items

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
                    self._remember_auth_config(cfg_id)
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
                    self._remember_auth_config(cfg_id)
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

    def _search_emails(
        self, *, user_id: str, connected_account_id: str, query: str, max_emails: int
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every matching email up to the limit, page by page, and whether more are left."""
        found: dict[str, dict[str, Any]] = {}
        page_token = ""
        while True:
            arguments: dict[str, Any] = {
                "query": query,
                "max_results": min(max_emails - len(found), GMAIL_PAGE_SIZE),
                "include_payload": True,
            }
            if page_token:
                arguments["page_token"] = page_token
            result = self._execute_tool(
                "GMAIL_FETCH_EMAILS",
                user_id=user_id,
                connected_account_id=connected_account_id,
                arguments=arguments,
            )
            if result.get("successful") is False:
                raise RuntimeError(str(result.get("error") or "GMAIL_FETCH_FAILED"))
            data = result.get("data") if isinstance(result.get("data"), dict) else result
            raw = (data.get("messages") or data.get("items")) if isinstance(data, dict) else None
            before = len(found)
            for position, msg in enumerate(raw if isinstance(raw, list) else ()):
                if isinstance(msg, dict):
                    key = str(msg.get("messageId") or msg.get("id") or f"{before}:{position}")
                    found.setdefault(key, msg)
            page_token = str(data.get("nextPageToken") or "") if isinstance(data, dict) else ""
            # A page with nothing new would repeat for ever.
            if not page_token or len(found) == before or len(found) >= max_emails:
                more_left = bool(page_token) and len(found) >= max_emails
                return list(found.values())[:max_emails], more_left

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
                raise FileTooLargeError("Gmail attachment exceeds 10 MB upload limit.")
            return content

        for container in (file_obj, data):
            for key in ("base64", "data", "content"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    decoded = _decode_base64_bytes(val)
                    if len(decoded) > MAX_UPLOAD_BYTES:
                        raise FileTooLargeError("Gmail attachment exceeds 10 MB upload limit.")
                    return decoded
        return b""

    def _read_file(
        self, user_id: str, file: FetchedGmailAttachment, inline_base64: str
    ) -> tuple[bytes, str]:
        """The bytes of one file, or why there are none. One bad file never stops the others.

        An unsafe download address is no bad file: that error stops the whole fetch.
        """
        try:
            data = (
                _decode_base64_bytes(inline_base64)
                if inline_base64
                else self._download_attachment_bytes(
                    user_id=user_id,
                    connected_account_id=file.account_id,
                    message_id=file.gmail_message_id,
                    attachment_id=file.gmail_attachment_id,
                    filename=file.filename,
                )
            )
        except httpx.HTTPError:
            return b"", "Could not download it. Try again in a few minutes"
        except (FileTooLargeError, binascii.Error) as exc:
            logger.warning("Left out an email attachment: %s", exc)
            return b"", "The file is damaged or larger than 10 MB"
        if not data or len(data) > MAX_UPLOAD_BYTES:
            return b"", "The file is empty or larger than 10 MB"
        return data, ""

    def fetch_invoice_attachments(
        self,
        *,
        user_id: str | None = None,
        days_back: int = 30,
        max_emails: int = DEFAULT_MAX_EMAILS,
        custom_query: str = "",
        connected_account_ids: list[str] | None = None,
        demo_mode: bool = False,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        bill_dates: tuple[date, date] | None = None,
        gateway: AIGateway | None = None,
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

        query_used = self.build_invoice_query(days_back, custom_query, bill_dates)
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
        unfinished: list[str] = []
        self.unread_inboxes = ()
        self.unfinished_inboxes = ()
        self.pictures_left_out = 0
        self.left_out = []

        for acct in target_accounts:
            acct_label = (
                acct.email_address or acct.alias or acct.connected_account_id
            )
            _emit(
                f"search_{acct.connected_account_id}",
                "running",
                f"Searching {acct_label}",
                search_words(days_back, bill_dates),
            )
            try:
                messages, more_left = self._search_emails(
                    user_id=uid,
                    connected_account_id=acct.connected_account_id,
                    query=query_used,
                    max_emails=max(1, min(int(max_emails), MAX_EMAILS_LIMIT)),
                )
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
            if more_left:
                unfinished.append(acct_label)
            total_emails_scanned += len(messages)
            _emit(
                f"search_{acct.connected_account_id}",
                "done",
                f"Searched {acct_label}",
                f"Emails found: {len(messages)}",
            )

            # Each file, with its content when Composio sent that along.
            found: dict[FetchedGmailAttachment, str] = {}
            for msg in messages:
                msg_id = str(msg.get("messageId") or msg.get("id") or "").strip()
                sender = str(msg.get("sender") or msg.get("from") or "Unknown sender").strip()
                subject = str(msg.get("subject") or "(No Subject)").strip()
                received_at = str(msg.get("messageTimestamp") or msg.get("date") or "").strip()
                snippet = _first_words(msg)
                for att in _collect_message_attachments(msg):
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
                    size = att.get("size")
                    if is_small_picture(
                        filename=filename,
                        mime_type=mime_type,
                        embedded=att.get("embedded") is True,
                        size=size if isinstance(size, int) else None,
                    ):
                        self.pictures_left_out += 1
                        continue

                    raw_inline = att.get("base64") or att.get("data")
                    file = FetchedGmailAttachment(
                        gmail_message_id=msg_id,
                        gmail_attachment_id=att_id,
                        sender=sender,
                        subject=subject,
                        received_at=received_at,
                        filename=filename,
                        mime_type=mime_type,
                        file_bytes=b"",
                        account_id=acct.connected_account_id,
                        account_label=acct_label,
                        snippet=snippet,
                    )
                    found[file] = raw_inline.strip() if isinstance(raw_inline, str) else ""

            wanted, left_out = keep_likely_bills(list(found), gateway)
            self.left_out += left_out
            with ThreadPoolExecutor(max_workers=DOWNLOADS_AT_ONCE) as pool:
                contents = [found[file] for file in wanted]
                results = pool.map(self._read_file, repeat(uid), wanted, contents)
                for file, (file_bytes, problem) in zip(wanted, results, strict=True):
                    step_id = f"dl_{file.gmail_message_id}_{file.gmail_attachment_id}"
                    if problem:
                        _emit(step_id, "skipped", f"Left out {file.filename}", problem)
                        skipped_unsupported.append(
                            (
                                file.gmail_message_id,
                                file.gmail_attachment_id,
                                file.sender,
                                file.subject,
                                file.filename,
                                acct_label,
                            )
                        )
                        continue
                    _emit(step_id, "done", f"Downloaded {file.filename}", f"From {file.sender}")
                    attachments.append(replace(file, file_bytes=file_bytes))

        self.unread_inboxes = tuple(unread)
        self.unfinished_inboxes = tuple(unfinished)
        return (
            "live_composio",
            query_used,
            len(target_accounts) - len(unread),
            total_emails_scanned,
            attachments,
            skipped_unsupported,
        )
