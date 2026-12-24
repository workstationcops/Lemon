"""Privacy-first local IMAP-over-TLS invoice connector (strictly inside src/ai/).

MUST NEVER import src.engine or src.db.
Connects directly from this computer to an approved mail host over IMAPS port 993
using a read-only mailbox session (``select(..., readonly=True)`` and
``BODY.PEEK[]``) so unread flags are never changed and no cloud proxy is needed.
"""

from __future__ import annotations

import email
import hashlib
import imaplib
import ipaddress
import logging
import re
import ssl
from collections.abc import Callable
from datetime import date, timedelta
from email.header import decode_header
from email.policy import default as default_email_policy
from pathlib import Path
from typing import Any

from src.ai.gateway import AIGateway, _get_setting, _load_dotenv_values
from src.ai.gmail_connector import (
    FetchedGmailAttachment,
    keep_likely_bills,
    mail_days,
    search_words,
)
from src.ingest.document_gate import NOT_A_BILL_TERMS, is_small_picture
from src.ingest.purchase_bills import (
    ALLOWED_UPLOAD_EXTS,
    ALLOWED_UPLOAD_MIMES,
    MAX_UPLOAD_BYTES,
    infer_mime_type,
)
from src.schema import (
    IMAPStatusResponse,
    IMAPTestResponse,
    SafeEndState,
)
from src.schemas.gmail import DEFAULT_MAX_EMAILS, MAX_EMAILS_LIMIT

logger = logging.getLogger(__name__)

DEFAULT_IMAP_HOST = "imap.gmail.com"
DEFAULT_IMAP_PORT = 993
DEFAULT_IMAP_FOLDER = "INBOX"
MAX_IMAP_CANDIDATES = 400  # emails opened to find the ones with files
ALLOWED_IMAP_HOSTS = frozenset(
    {
        "imap.gmail.com",
        "imap.googlemail.com",
        "imap.zoho.in",
        "imap.zoho.com",
        "imappro.zoho.in",
        "imappro.zoho.com",
        "outlook.office365.com",
        "imap.mail.yahoo.com",
        "imap.fastmail.com",
    }
)
DEFAULT_IMAP_SETUP_STEPS: tuple[str, ...] = (
    "Turn on 2-Step Verification for your email account. Then make an app password in its "
    "security settings (in Google: Security, then App passwords).",
    "Open Setup, then Connected Accounts, and look for \"Bills from your email\". Type your email "
    "address and the app password there. Lemon connects straight from this computer and does "
    "not save the app password.",
    "Press \"Test connection\", then \"Fetch bills directly\". Lemon only reads your inbox, so "
    "unread emails stay unread.",
)
_SIGN_IN_ERROR_RE = re.compile(r"auth|log\s?in|credential|password", re.IGNORECASE)
_IMAP_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_FOLDER_RE = re.compile(r"^[A-Za-z0-9 _/\[\]\.-]{1,80}$")
_EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")


def _validate_imap_host(host: str) -> str:
    """Allow only explicit approved IMAPS hostnames; block IPs, SSRF and junk hosts."""
    cleaned = (host or "").strip().lower()
    if not cleaned:
        raise ValueError("IMAP host cannot be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("IMAP host contains invalid control characters or whitespace.")
    try:
        ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    else:
        raise ValueError(
            f"Blocked IP literal IMAP host '{cleaned}'. Use an approved mail server hostname."
        )
    if cleaned not in ALLOWED_IMAP_HOSTS:
        raise ValueError(
            f"Blocked unapproved IMAP host '{cleaned}'. Choose an approved IMAPS mail server."
        )
    return cleaned


def _validate_imap_port(port: int) -> int:
    """TLS-only IMAPS: only port 993 is allowed (blocks plaintext 143 and SSRF probing)."""
    try:
        cleaned = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError("IMAP port must be the TLS port 993.") from exc
    if cleaned != DEFAULT_IMAP_PORT:
        raise ValueError(
            f"Blocked IMAP port {cleaned}. Only TLS-only IMAPS port 993 is allowed."
        )
    return cleaned


def _validate_imap_folder(folder: str) -> str:
    cleaned = (folder or "").strip()
    if not cleaned:
        raise ValueError("IMAP folder cannot be empty.")
    if any(ch in cleaned for ch in ("\r", "\n", '"', "\\")):
        raise ValueError("IMAP folder contains blocked characters.")
    if not _FOLDER_RE.fullmatch(cleaned):
        raise ValueError(
            "IMAP folder must be 1-80 characters of letters, digits, spaces, '_', '/', '[', ']', '.' or '-'."
        )
    return cleaned


def _validate_email_address(email_address: str) -> str:
    cleaned = (email_address or "").strip()
    if not cleaned:
        raise ValueError("Email address cannot be empty.")
    if len(cleaned) > 254:
        raise ValueError("Email address is too long.")
    if any(ch in cleaned for ch in ("\r", "\n")) or re.search(r"\s", cleaned):
        raise ValueError("Email address contains invalid whitespace or newline characters.")
    if not _EMAIL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid email address '{cleaned}'.")
    return cleaned


def _normalize_app_password(app_password: str) -> str:
    raw = app_password or ""
    if "\r" in raw or "\n" in raw:
        raise ValueError("App Password contains blocked newline characters.")
    return raw.replace(" ", "").strip()


def _sanitize_imap_error(exc: Exception, *, secret: str = "") -> str:
    """Return a concise, secret-scrubbed IMAP error message (never leaks App Password)."""
    detail = str(exc) or type(exc).__name__
    cleaned_secret = (secret or "").strip()
    if cleaned_secret:
        variants = {cleaned_secret}
        spaced = " ".join(
            cleaned_secret[i : i + 4] for i in range(0, len(cleaned_secret), 4)
        )
        if spaced:
            variants.add(spaced)
        variants.add(cleaned_secret.replace(" ", ""))
        for variant in sorted(variants, key=len, reverse=True):
            if variant:
                detail = re.sub(re.escape(variant), "[redacted]", detail, flags=re.I)
    return " ".join(detail.split())[:200]


def plain_mail_error(exc: Exception, *, secret: str = "") -> str:
    """Why the inbox could not be read, in words a founder can act on."""
    # A connection that breaks off names the command it broke in, such as LOGIN.
    if isinstance(exc, (OSError, imaplib.IMAP4.abort)):
        return "Lemon could not reach the mail server. Check your internet connection."
    if isinstance(exc, imaplib.IMAP4.error) and _SIGN_IN_ERROR_RE.search(str(exc)):
        return (
            "The mail server did not accept the email address or the app password. Use the "
            "16-character app password, not your normal password."
        )
    return f"The mail server answered with an error: {_sanitize_imap_error(exc, secret=secret)}"


def _sanitize_attachment_filename(raw_filename: str) -> str:
    """Decode MIME headers, strip directory traversal, and remove control characters."""
    text = raw_filename or ""
    if not text:
        return ""
    try:
        decoded_parts: list[str] = []
        for chunk, charset in decode_header(text):
            if isinstance(chunk, bytes):
                decoded_parts.append(chunk.decode(charset or "utf-8", errors="replace"))
            else:
                decoded_parts.append(str(chunk))
        text = "".join(decoded_parts)
    except (ValueError, LookupError, UnicodeError):
        pass
    text = text.replace("\\", "/").split("/")[-1]
    text = re.sub(r"[\x00-\x1f\x7f]+", "", text).strip()
    if text in {"", ".", ".."}:
        return ""
    return text[:200]


def _imap_day(day: date) -> str:
    """DD-Mon-YYYY in English, whatever language this computer uses."""
    return f"{day.day:02d}-{_IMAP_MONTHS[day.month - 1]}-{day.year}"


def _imap_window(
    days_back: int, bill_dates: tuple[date, date] | None, today: date | None = None
) -> tuple[str, str]:
    """The IMAP days to search from and to stop before. The second is "" for "until now"."""
    if bill_dates is not None:
        first, stop = mail_days(bill_dates)
        return _imap_day(first), _imap_day(stop)
    safe_days = max(1, min(int(days_back), 365))
    return _imap_day((today or date.today()) - timedelta(days=safe_days)), ""


def _first_words(msg: Any) -> str:
    """The first words of an email, or "" when it has no plain text."""
    try:
        body = msg.get_body(preferencelist=("plain",))
        return " ".join(body.get_content()[:2000].split())[:500] if body is not None else ""
    except (LookupError, ValueError, AttributeError):
        return ""


def _extract_fetch_bytes(fetch_data: Any) -> bytes:
    """Extract raw RFC 5322 message bytes from an imaplib UID FETCH response."""
    if not isinstance(fetch_data, (list, tuple)):
        return b""
    fallback: list[bytes] = []
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2:
            payload = item[1]
            if isinstance(payload, (bytes, bytearray)):
                return bytes(payload)
        elif isinstance(item, (bytes, bytearray)):
            fallback.append(bytes(item))
    for candidate in fallback:
        if b":" in candidate:
            return candidate
    return fallback[0] if fallback else b""


def _parse_select_count(select_data: Any) -> int:
    if isinstance(select_data, (list, tuple)) and select_data:
        raw = select_data[0]
    else:
        raw = select_data
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("ascii", errors="ignore")
    match = re.search(r"\d+", str(raw or ""))
    return int(match.group(0)) if match else 0


class LocalIMAPClient:
    """Direct, privacy-first, read-only local IMAP-over-TLS (port 993) invoice fetcher."""

    def __init__(
        self,
        *,
        email_address: str | None = None,
        app_password: str | None = None,
        host: str | None = None,
        port: int | None = None,
        folder: str | None = None,
        env_path: Path | None = None,
        timeout_s: float = 20.0,
        imap_factory: Callable[[str, int, ssl.SSLContext, float], Any] | None = None,
    ) -> None:
        dotenv = _load_dotenv_values(env_path)
        explicit_env = env_path is not None
        raw_email = (
            email_address
            if email_address is not None
            else _get_setting(
                "LEMON_IMAP_EMAIL", "", dotenv, explicit_env_path=explicit_env
            )
        )
        self.email_address = (
            _validate_email_address(raw_email) if (raw_email or "").strip() else ""
        )
        raw_password = (
            app_password
            if app_password is not None
            else _get_setting(
                "LEMON_IMAP_APP_PASSWORD", "", dotenv, explicit_env_path=explicit_env
            )
        )
        self.app_password = (
            _normalize_app_password(raw_password) if (raw_password or "").strip() else ""
        )

        if host is not None:
            raw_host = host
        else:
            env_host = _get_setting(
                "LEMON_IMAP_HOST", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            raw_host = env_host or DEFAULT_IMAP_HOST
        self.host = _validate_imap_host(raw_host)

        if port is not None:
            raw_port: Any = port
        else:
            env_port = _get_setting(
                "LEMON_IMAP_PORT", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            raw_port = env_port or DEFAULT_IMAP_PORT
        self.port = _validate_imap_port(raw_port)

        if folder is not None:
            raw_folder = folder
        else:
            env_folder = _get_setting(
                "LEMON_IMAP_FOLDER", "", dotenv, explicit_env_path=explicit_env
            ).strip()
            raw_folder = env_folder or DEFAULT_IMAP_FOLDER
        self.folder = _validate_imap_folder(raw_folder)

        self.timeout_s = timeout_s
        self._imap_factory = imap_factory
        # Set by a fetch when the inbox has more emails than it looks at in one go.
        self.unfinished_inboxes: tuple[str, ...] = ()
        # Small pictures, and files whose email showed that they are no bills, and why.
        self.pictures_left_out = 0
        self.left_out: list[tuple[FetchedGmailAttachment, str]] = []

    @property
    def is_configured(self) -> bool:
        return bool(self.email_address and self.app_password)

    @property
    def account_id(self) -> str:
        if not self.email_address:
            return ""
        digest = hashlib.sha256(self.email_address.lower().encode("utf-8")).hexdigest()[:12]
        return f"imap-{digest}"

    def _folder_arg(self) -> str:
        return f'"{self.folder}"' if " " in self.folder else self.folder

    def _open_connection(self) -> Any:
        ctx = ssl.create_default_context()
        if self._imap_factory is not None:
            return self._imap_factory(self.host, self.port, ctx, self.timeout_s)
        return imaplib.IMAP4_SSL(
            host=self.host,
            port=self.port,
            ssl_context=ctx,
            timeout=self.timeout_s,
        )

    def get_status(
        self,
        *,
        synced_emails_count: int = 0,
        last_sync_at: str = "",
    ) -> IMAPStatusResponse:
        if self.is_configured:
            plain = f"{self.email_address} is set up on this computer. Lemon only reads it."
        else:
            plain = "Type your email address and app password to bring in bills from your inbox."
        return IMAPStatusResponse(
            configured=self.is_configured,
            host=self.host,
            port=self.port,
            folder=self.folder,
            email_address=self.email_address,
            allowed_hosts=tuple(sorted(ALLOWED_IMAP_HOSTS)),
            synced_emails_count=synced_emails_count,
            last_sync_at=last_sync_at,
            plain_english_status=plain,
            setup_steps=DEFAULT_IMAP_SETUP_STEPS,
        )

    def test_connection(self) -> IMAPTestResponse:
        if not self.is_configured:
            return IMAPTestResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                connected=False,
                host=self.host,
                port=self.port,
                folder=self.folder,
                email_address=self.email_address,
                plain_english_message="Type your email address and app password first.",
            )
        conn: Any = None
        try:
            conn = self._open_connection()
            conn.login(self.email_address, self.app_password)
            typ, select_data = conn.select(self._folder_arg(), readonly=True)
            if typ != "OK":
                raise imaplib.IMAP4.error("Could not open mailbox read-only.")
            return IMAPTestResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                connected=True,
                host=self.host,
                port=self.port,
                folder=self.folder,
                email_address=self.email_address,
                message_count=_parse_select_count(select_data),
                plain_english_message=(
                    f"Connected to {self.email_address}. Lemon only reads this inbox."
                ),
            )
        except Exception as exc:
            return IMAPTestResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                connected=False,
                host=self.host,
                port=self.port,
                folder=self.folder,
                email_address=self.email_address,
                plain_english_message=plain_mail_error(exc, secret=self.app_password),
            )
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception as exc:
                    logger.debug("IMAP logout cleanup skipped: %s", type(exc).__name__)

    def build_search_label(
        self,
        days_back: int = 30,
        custom_query: str = "",
        bill_dates: tuple[date, date] | None = None,
    ) -> str:
        since, before = _imap_window(days_back, bill_dates)
        label = f"IMAP SINCE {since}{f' BEFORE {before}' if before else ''} ({self.folder})"
        cleaned_query = re.sub(r'[\r\n"]+', " ", custom_query or "").strip()
        if cleaned_query:
            label += f" filter: {cleaned_query[:80]}"
        return label

    def fetch_invoice_attachments(
        self,
        *,
        days_back: int = 30,
        max_emails: int = DEFAULT_MAX_EMAILS,
        custom_query: str = "",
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
        if not self.is_configured:
            raise ValueError("IMAP_CREDENTIALS_MISSING")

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

        safe_max = max(1, min(int(max_emails), MAX_EMAILS_LIMIT))
        candidate_limit = min(max(safe_max * 4, 40), MAX_IMAP_CANDIDATES)
        self.unfinished_inboxes = ()
        self.pictures_left_out = 0
        self.left_out = []
        since, before = _imap_window(days_back, bill_dates)
        query_used = self.build_search_label(days_back, custom_query, bill_dates)
        # The mail server leaves statements out itself, so they are never downloaded.
        search_terms = ["SINCE", since, *(["BEFORE", before] if before else [])]
        for term in NOT_A_BILL_TERMS:
            search_terms += ["NOT", "SUBJECT", f'"{term}"']
        cleaned_query = (custom_query or "").strip().lower()
        acct_label = self.email_address
        attachments: list[FetchedGmailAttachment] = []
        skipped_unsupported: list[tuple[str, str, str, str, str, str]] = []
        emails_scanned = 0

        _emit("check_inboxes", "running", "Opening your inbox", self.email_address)
        conn: Any = None
        try:
            conn = self._open_connection()
            conn.login(self.email_address, self.app_password)
            typ, _select_data = conn.select(self._folder_arg(), readonly=True)
            if typ != "OK":
                raise imaplib.IMAP4.error("Could not open mailbox read-only.")
            _emit(
                "check_inboxes",
                "done",
                f"Connected to {self.email_address}",
                "Lemon only reads this inbox",
            )
            _emit(
                "search_imap",
                "running",
                search_words(days_back, bill_dates),
                f"Since {since}",
            )
            search_typ, search_data = conn.uid("SEARCH", None, *search_terms)
            if search_typ != "OK":
                raise imaplib.IMAP4.error("IMAP SEARCH failed.")
            raw_search = b""
            if isinstance(search_data, (list, tuple)) and search_data:
                first = search_data[0]
                if isinstance(first, (bytes, bytearray)):
                    raw_search = bytes(first)
                elif isinstance(first, str):
                    raw_search = first.encode("ascii", errors="ignore")
            elif isinstance(search_data, (bytes, bytearray)):
                raw_search = bytes(search_data)
            uids = [
                tok for tok in raw_search.decode("ascii", errors="ignore").split() if tok.isdigit()
            ]
            uids.reverse()
            _emit(
                "search_imap",
                "done",
                f"Emails found: {len(uids)}",
                f"Checking the newest {min(len(uids), candidate_limit)}",
            )

            if len(uids) > candidate_limit:
                self.unfinished_inboxes = (acct_label,)
            for uid_str in uids[:candidate_limit]:
                if emails_scanned >= safe_max:
                    self.unfinished_inboxes = (acct_label,)
                    break
                fetch_typ, fetch_data = conn.uid("FETCH", uid_str, "(BODY.PEEK[])")
                if fetch_typ != "OK":
                    continue
                raw_message = _extract_fetch_bytes(fetch_data)
                if not raw_message:
                    continue
                msg = email.message_from_bytes(raw_message, policy=default_email_policy)
                sender = str(msg.get("From") or "Unknown sender").strip()
                subject = str(msg.get("Subject") or "(No Subject)").strip()
                received_at = str(msg.get("Date") or "").strip()

                subject_lower = subject.lower()
                if any(term in subject_lower for term in NOT_A_BILL_TERMS):
                    _emit(
                        f"filter_{uid_str}",
                        "skipped",
                        f"Left out: {subject[:80]}",
                        "Bank, card and loan statements are not bills",
                    )
                    continue

                attachment_parts: list[tuple[Any, str]] = []
                for part in msg.walk():
                    if part.is_multipart():
                        continue
                    disposition = (part.get_content_disposition() or "").lower()
                    raw_name = part.get_filename() or ""
                    if not raw_name and disposition != "attachment":
                        continue
                    clean_name = _sanitize_attachment_filename(str(raw_name))
                    if not clean_name:
                        clean_name = f"attachment-{len(attachment_parts)}"
                    attachment_parts.append((part, clean_name))

                if not attachment_parts:
                    continue
                if cleaned_query:
                    haystacks = [subject_lower, sender.lower(), *(n.lower() for _, n in attachment_parts)]
                    if not any(cleaned_query in hay for hay in haystacks):
                        continue

                emails_scanned += 1
                msg_id = f"imap:{uid_str}"
                snippet = _first_words(msg)

                for part_idx, (part, filename) in enumerate(attachment_parts):
                    raw_payload = part.get_payload(decode=True)
                    file_bytes = raw_payload if isinstance(raw_payload, (bytes, bytearray)) else b""
                    file_bytes = bytes(file_bytes)
                    digest = hashlib.sha256(
                        file_bytes if file_bytes else f"{uid_str}:{part_idx}:{filename}".encode("utf-8")
                    ).hexdigest()[:12]
                    att_id = f"part-{part_idx}-{digest}"
                    raw_mime = str(part.get_content_type() or "").strip()
                    mime_type = infer_mime_type(filename, raw_mime)
                    ext = Path(filename).suffix.lower()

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
                    if is_small_picture(
                        filename=filename,
                        mime_type=mime_type,
                        embedded=bool(part.get("Content-ID"))
                        or part.get_content_disposition() == "inline",
                        size=len(file_bytes),
                    ):
                        self.pictures_left_out += 1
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
                            account_id=self.account_id,
                            account_label=acct_label,
                            snippet=snippet,
                        )
                    )
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception as exc:
                    logger.debug("IMAP logout cleanup skipped: %s", type(exc).__name__)

        # IMAP sends an email whole, so here the check saves the reading, not the download.
        attachments, self.left_out = keep_likely_bills(attachments, gateway)
        return (
            "live_imap",
            query_used,
            1,
            emails_scanned,
            attachments,
            skipped_unsupported,
        )
