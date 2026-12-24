"""Isolated Playwright Browser Co-Pilot ("Browser Use") runtime & AI step helper.

MUST NEVER import src.engine or src.db.
Safety rules:
- Strict HTTPS .gov.in portal host allowlist only.
- Visible browser window only (headless=False) for live founder collaboration.
- Refuses to type into CAPTCHA, OTP, Aadhaar, password, PIN, DSC, payment, or submit fields.
"""

from __future__ import annotations

import atexit
import importlib.util
import ipaddress
import logging
import os
import queue
import re
import threading
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.ai.decisions import DecisionsClient
from src.ai import guard
from src.ai.gateway import AIGateway
from src.ai.intent_decisions import check_browser_safety
from src.schema import (
    BrowserHelperAskResponse,
    BrowserPageSnapshot,
    BrowserPrefillField,
    BrowserRuntimeCapabilities,
    BrowserSessionState,
)

logger = logging.getLogger(__name__)

ALLOWED_PORTAL_HOSTS = frozenset(
    {
        "udyamregistration.gov.in",
        "www.udyamregistration.gov.in",
        "reg.gst.gov.in",
        "services.gst.gov.in",
        "tmrsearch.ipindia.gov.in",
        "ipindiaonline.gov.in",
    }
)

FORBIDDEN_FIELD_TOKENS: tuple[str, ...] = (
    "captcha",
    "otp",
    "aadhaar",
    "aadhar",
    "password",
    "passwd",
    "pin",
    "dsc",
    "token",
    "cvv",
    "card",
    "submit",
    "pay",
    "payment",
)

FORBIDDEN_ACTION_TOKENS: tuple[str, ...] = (
    *FORBIDDEN_FIELD_TOKENS,
    "checkout",
    "login",
    "log in",
    "sign in",
    "delete",
    "remove account",
    "verify you are human",
)

HUMAN_GATE_PAGE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("recaptcha", "Google reCAPTCHA verification detected on page"),
    ("hcaptcha", "hCaptcha verification detected on page"),
    ("turnstile", "Cloudflare anti-bot verification detected on page"),
    ("verify you are human", "Human verification check detected on page"),
    ("captcha", "CAPTCHA challenge detected on page"),
    ("one-time password", "One-Time Password (OTP) prompt detected on page"),
    ("enter otp", "OTP entry prompt detected on page"),
    ("aadhaar", "Aadhaar verification step detected on page"),
    ("password", "Account password / sign-in gate detected on page"),
    ("sign in", "Account sign-in gate detected on page"),
)

BYPASS_INTENT_RE = re.compile(
    r"\b(bypass|solve|crack|break|skip|auto[\s-]?fill)\b.*\b(captcha|otp|aadhaar|aadhar|dsc|password|biometric)\b"
    r"|\b(captcha|otp|aadhaar|aadhar|dsc|password|biometric)\b.*\b(bypass|solve|crack|break|skip)\b",
    re.IGNORECASE,
)


def validate_portal_url(url: str) -> str:
    """Ensure the URL uses HTTPS and points strictly to an allowlisted .gov.in portal host."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_PORTAL_HOSTS:
        raise ValueError(
            f"Blocked non-gov.in or insecure website URL '{url}'. "
            f"Only HTTPS {sorted(ALLOWED_PORTAL_HOSTS)} are permitted."
        )
    return cleaned


def validate_public_web_url(url: str) -> str:
    """Allow any public https:// website while blocking localhost, private IPs, and unsafe schemes."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Please provide a public website URL (e.g. https://admin.shopify.com).")
    low = raw.lower()
    if low.startswith(("javascript:", "data:", "file:", "about:")):
        raise ValueError(f"Blocked unsafe URL scheme '{raw}'. Only public https:// websites are allowed.")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError(
            f"Blocked non-HTTPS URL '{url}'. Lemon only opens secure https:// websites."
        )
    if (
        not host
        or "." not in host
        or host == "localhost"
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        raise ValueError(
            f"Blocked local or internal host '{host or url}'. Only public internet websites are allowed."
        )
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
        or ip_obj.is_unspecified
    ):
        raise ValueError(f"Blocked private or loopback IP '{host}'. Only public websites are allowed.")
    return raw


def is_safe_action_target(target: str) -> bool:
    """Reject any UI action target that mentions CAPTCHA, OTP, password, Aadhaar, payment, or submit."""
    low = (target or "").strip().lower()
    if not low:
        return False
    tokens = re.findall(r"[a-z0-9]+", low)
    for forbidden in FORBIDDEN_ACTION_TOKENS:
        # Short words count only as whole words: "pin" is not in "shopping".
        if forbidden in tokens or (len(forbidden) >= 6 and forbidden in low):
            return False
    return True


def is_safe_prefill_field(field: BrowserPrefillField) -> bool:
    """Reject any field key, label, or CSS selector that touches sensitive auth/CAPTCHA/payment inputs."""
    haystack = " ".join(
        [field.field_key.lower(), field.label.lower(), *(h.lower() for h in field.selector_hints)]
    )
    tokens = re.findall(r"[a-z0-9]+", haystack)
    for forbidden in FORBIDDEN_FIELD_TOKENS:
        if forbidden in tokens or forbidden in haystack:
            return False
    return True


_BROWSER_PLACES: dict[str, tuple[str, ...]] = {
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        "/Applications/Google Chrome.app",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/opt/google/chrome/chrome",
    ),
    "msedge": (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Microsoft Edge.app",
        "/usr/bin/microsoft-edge",
        "/usr/bin/microsoft-edge-stable",
    ),
}
_PLAYWRIGHT_BROWSERS = (
    r"%LOCALAPPDATA%\ms-playwright",
    "~/Library/Caches/ms-playwright",
    "~/.cache/ms-playwright",
)


def detect_local_browsers() -> tuple[str, ...]:
    """The browsers on this computer that Lemon can open, the usual one first."""
    found = [
        name
        for name, places in _BROWSER_PLACES.items()
        if any(Path(os.path.expandvars(place)).exists() for place in places)
    ]
    for place in _PLAYWRIGHT_BROWSERS:
        folder = Path(os.path.expandvars(place)).expanduser()
        if folder.is_dir() and any(folder.glob("chromium-*")):
            found.append("chromium")
            break
    return tuple(found)


def get_runtime_capabilities() -> BrowserRuntimeCapabilities:
    """Inspect whether Playwright and at least one local Chromium/Chrome/Edge browser are available."""
    pw_ok = importlib.util.find_spec("playwright") is not None
    browsers = detect_local_browsers()
    return BrowserRuntimeCapabilities(
        playwright_installed=pw_ok,
        available_browsers=browsers,
        live_browser_ready=pw_ok and len(browsers) > 0,
        safety_policy=(
            "Works on official government websites AND any public HTTPS website you ask; blocks local/private "
            "addresses; visible browser window only; Lemon never solves picture codes, OTPs, passwords, "
            "Aadhaar checks, digital signatures or payments."
        ),
    )


def _capture_snapshot_from_page(page: Any) -> BrowserPageSnapshot:
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    url = str(page.url or "")
    try:
        title = str(page.title() or "")
    except Exception:
        title = ""
    try:
        raw_text = str(page.inner_text("body", timeout=2500) or "")
    except Exception:
        raw_text = ""
    masked = re.sub(r"\b\d{4}\s?\d{4}\s?\d{4}\b", "XXXX-XXXX-XXXX", raw_text)
    compact = re.sub(r"\s+", " ", masked).strip()[:1800]

    low_haystack = f"{title} {compact}".lower()
    detected_gate = False
    detected_reason = ""
    for needle, reason in HUMAN_GATE_PAGE_PATTERNS:
        if needle in low_haystack:
            detected_gate = True
            detected_reason = reason
            break
    if not detected_gate:
        try:
            if page.locator("input[type='password']").count() > 0:
                detected_gate = True
                detected_reason = "Password input detected on page — founder signs in directly."
        except Exception as exc:
            logger.debug("Password input probe skipped: %s", type(exc).__name__)

    safe_links: list[str] = []
    try:
        raw_labels = page.eval_on_selector_all(
            "a, button",
            "els => els.slice(0, 60).map(e => (e.innerText || '').trim()).filter(t => t.length >= 2 && t.length <= 60)",
        )
        seen: set[str] = set()
        for label in raw_labels or []:
            clean = re.sub(r"\s+", " ", str(label)).strip()
            if clean and clean not in seen and is_safe_action_target(clean):
                seen.add(clean)
                safe_links.append(clean)
                if len(safe_links) >= 12:
                    break
    except Exception as exc:
        logger.debug("Safe link capture skipped: %s", type(exc).__name__)

    return BrowserPageSnapshot(
        url=url,
        title=title,
        text_excerpt=compact,
        detected_human_gate=detected_gate,
        detected_human_gate_reason=detected_reason,
        visible_safe_links=tuple(safe_links),
        captured_at=now_iso,
    )


class _PlaywrightSessionWorker:
    """Dedicated single-thread Playwright controller preserving greenlet thread affinity."""

    def __init__(self, portal_url: str, *, allow_any_public_https: bool = False) -> None:
        self.portal_url = (
            validate_public_web_url(portal_url)
            if allow_any_public_https
            else validate_portal_url(portal_url)
        )
        self._cmd_queue: queue.Queue[tuple[str, Any, queue.Queue[Any]]] = queue.Queue()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        from playwright.sync_api import sync_playwright

        pw = None
        browser = None
        page = None
        try:
            pw = sync_playwright().start()
            launch_err: Exception | None = None
            for channel in (None, "chrome", "msedge"):
                try:
                    kwargs: dict[str, Any] = {"headless": False}
                    if channel is not None:
                        kwargs["channel"] = channel
                    browser = pw.chromium.launch(**kwargs)
                    break
                except Exception as exc:
                    launch_err = exc
                    browser = None
            if browser is None:
                raise RuntimeError(f"Could not launch Chromium/Chrome/Edge: {launch_err}")

            context = browser.new_context(viewport={"width": 1280, "height": 860})
            page = context.new_page()
            page.goto(self.portal_url, wait_until="domcontentloaded", timeout=25000)

            while True:
                cmd, payload, reply_q = self._cmd_queue.get()
                if cmd == "ping":
                    reply_q.put((True, "Live visible browser window open."))
                elif cmd == "prefill":
                    filled: set[str] = set()
                    notes: list[str] = []
                    for field in payload:
                        if not is_safe_prefill_field(field):
                            notes.append(f"Blocked unsafe field '{field.label}'.")
                            continue
                        if not field.selector_hints or not field.value.strip():
                            continue
                        matched = False
                        for selector in field.selector_hints:
                            try:
                                loc = page.locator(selector).first
                                if loc.count() == 0:
                                    continue
                                tag = loc.evaluate("el => el.tagName.toLowerCase()", timeout=1200)
                                if tag == "select":
                                    loc.select_option(label=field.value, timeout=1200)
                                else:
                                    loc.fill(field.value, timeout=1200)
                                filled.add(field.field_key)
                                matched = True
                                break
                            except Exception as exc:
                                logger.debug(
                                    "Prefill selector attempt failed: %s", type(exc).__name__
                                )
                                continue
                        if not matched:
                            notes.append(f"Use Copy button for '{field.label}'.")
                    note_text = (
                        f"Auto-filled {len(filled)} field(s) in live browser. " + " ".join(notes[:2])
                    ).strip()
                    reply_q.put((filled, note_text))
                elif cmd == "read":
                    reply_q.put(_capture_snapshot_from_page(page))
                elif cmd == "navigate":
                    target_url = validate_public_web_url(str(payload))
                    page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
                    snap = _capture_snapshot_from_page(page)
                    reply_q.put((True, snap, f"Navigated live browser to {snap.url}."))
                elif cmd == "action":
                    act_type, target, val = payload
                    if act_type == "click_text":
                        clicked = False
                        for role in ("link", "button"):
                            try:
                                loc = page.get_by_role(role, name=str(target)).first
                                if loc.count() > 0:
                                    loc.click(timeout=3000)
                                    clicked = True
                                    break
                            except Exception as exc:
                                logger.debug(
                                    "Action role click attempt failed: %s", type(exc).__name__
                                )
                                continue
                        if not clicked:
                            page.get_by_text(str(target), exact=False).first.click(timeout=3000)
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=5000)
                        except Exception as exc:
                            logger.debug(
                                "Post-click load wait skipped: %s", type(exc).__name__
                            )
                        snap = _capture_snapshot_from_page(page)
                        reply_q.put((True, snap, f"Clicked '{target}' in live browser."))
                    elif act_type == "fill_label":
                        try:
                            page.get_by_label(str(target), exact=False).first.fill(
                                str(val), timeout=2500
                            )
                        except Exception:
                            page.get_by_placeholder(str(target), exact=False).first.fill(
                                str(val), timeout=2500
                            )
                        snap = _capture_snapshot_from_page(page)
                        reply_q.put((True, snap, f"Filled '{target}' in live browser."))
                    else:
                        reply_q.put((False, None, f"Unsupported action '{act_type}'."))
                elif cmd == "close":
                    reply_q.put(True)
                    break
        except Exception as exc:
            # Drain startup ping or queued commands cleanly with failure
            while True:
                try:
                    cmd, _payload, reply_q = self._cmd_queue.get_nowait()
                    reply_q.put((False, f"Browser worker error: {exc}"))
                except queue.Empty:
                    break
            self._startup_error = str(exc)
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception as exc:
                logger.debug("Browser close cleanup skipped: %s", type(exc).__name__)
            try:
                if pw is not None:
                    pw.stop()
            except Exception as exc:
                logger.debug("Playwright stop cleanup skipped: %s", type(exc).__name__)

    def wait_ready(self, timeout_s: float = 30.0) -> tuple[bool, str]:
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("ping", None, reply_q))
        try:
            ok, msg = reply_q.get(timeout=timeout_s)
            return bool(ok), str(msg)
        except queue.Empty:
            return False, getattr(
                self, "_startup_error", "Timed out waiting for live browser window."
            )

    def prefill(
        self, fields: tuple[BrowserPrefillField, ...], timeout_s: float = 20.0
    ) -> tuple[set[str], str]:
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("prefill", fields, reply_q))
        try:
            res = reply_q.get(timeout=timeout_s)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], set):
                return res[0], str(res[1])
            return set(), "The page layout is different — use the Copy button for each detail."
        except queue.Empty:
            return set(), "The browser took too long — use the Copy button for each detail."

    def read_snapshot(self, timeout_s: float = 15.0) -> BrowserPageSnapshot | None:
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("read", None, reply_q))
        try:
            res = reply_q.get(timeout=timeout_s)
            return res if isinstance(res, BrowserPageSnapshot) else None
        except queue.Empty:
            return None

    def navigate(
        self, url: str, timeout_s: float = 30.0
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        safe_url = validate_public_web_url(url)
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("navigate", safe_url, reply_q))
        try:
            res = reply_q.get(timeout=timeout_s)
            if isinstance(res, tuple) and len(res) == 3:
                return bool(res[0]), res[1] if isinstance(res[1], BrowserPageSnapshot) else None, str(res[2])
            if isinstance(res, tuple) and len(res) == 2:
                return bool(res[0]), None, str(res[1])
            return False, None, "Navigation failed."
        except queue.Empty:
            return False, None, f"Timed out opening {safe_url}."

    def perform_action(
        self, action_type: str, target: str, value: str = "", timeout_s: float = 20.0
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        if action_type == "navigate":
            return self.navigate(target, timeout_s=timeout_s)
        if not is_safe_action_target(target):
            raise ValueError(
                f"Blocked unsafe action target '{target}'. Lemon refuses to automate picture codes, OTPs, Aadhaar checks, passwords, DSC or payments."
            )
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("action", (action_type, target, value), reply_q))
        try:
            res = reply_q.get(timeout=timeout_s)
            if isinstance(res, tuple) and len(res) == 3:
                return bool(res[0]), res[1] if isinstance(res[1], BrowserPageSnapshot) else None, str(res[2])
            if isinstance(res, tuple) and len(res) == 2:
                return bool(res[0]), None, str(res[1])
            return False, None, f"Could not perform action on '{target}'."
        except queue.Empty:
            return False, None, f"Timed out trying '{action_type}' on '{target}'."

    def close(self) -> None:
        if not self._thread.is_alive():
            return
        reply_q: queue.Queue[Any] = queue.Queue()
        self._cmd_queue.put(("close", None, reply_q))
        try:
            reply_q.get(timeout=5.0)
        except queue.Empty:
            pass


class BrowserCopilotRuntime:
    """Thread-safe manager for active visible Playwright portal sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[str, _PlaywrightSessionWorker] = {}

    def start_live_session(
        self,
        session_id: str,
        portal_url: str,
        *,
        allow_any_public_https: bool = False,
    ) -> tuple[bool, str]:
        safe_url = (
            validate_public_web_url(portal_url)
            if allow_any_public_https
            else validate_portal_url(portal_url)
        )
        caps = get_runtime_capabilities()
        if not caps.live_browser_ready:
            return (
                False,
                "Playwright browser binary not detected locally; continuing in safe Guided Preview mode.",
            )
        worker = _PlaywrightSessionWorker(
            safe_url, allow_any_public_https=allow_any_public_https
        )
        ok, msg = worker.wait_ready()
        if not ok:
            worker.close()
            return False, msg
        with self._lock:
            old = self._workers.pop(session_id, None)
            self._workers[session_id] = worker
        if old is not None:
            old.close()
        return True, msg

    def read_page_snapshot(self, session_id: str) -> BrowserPageSnapshot | None:
        with self._lock:
            worker = self._workers.get(session_id)
        if worker is None:
            return None
        return worker.read_snapshot()

    def navigate_session(
        self, session_id: str, url: str
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        safe_url = validate_public_web_url(url)
        with self._lock:
            worker = self._workers.get(session_id)
        if worker is None:
            return False, None, "No live browser window is open for this session."
        return worker.navigate(safe_url)

    def perform_safe_action(
        self,
        session_id: str,
        action_type: str,
        target: str,
        value: str = "",
        *,
        decisions_client: DecisionsClient | None = None,
        _safety_checked: bool = False,
    ) -> tuple[bool, BrowserPageSnapshot | None, str]:
        if action_type == "navigate":
            return self.navigate_session(session_id, target)
        if not _safety_checked:
            verdict = check_browser_safety(
                action_type=action_type,
                target=target,
                value=value,
                client=decisions_client,
            )
            if verdict.blocked:
                raise ValueError(verdict.plain_english_message)
        if not is_safe_action_target(target):
            raise ValueError(
                f"Blocked unsafe action target '{target}'. Lemon never clicks or fills picture codes, OTPs, passwords, Aadhaar, DSC or payment fields."
            )
        with self._lock:
            worker = self._workers.get(session_id)
        if worker is None:
            return False, None, "Action verified as safe; open a live browser window to click on live web pages."
        return worker.perform_action(action_type, target, value)

    def prefill_step_fields(
        self, session_id: str, fields: tuple[BrowserPrefillField, ...]
    ) -> tuple[set[str], str]:
        safe_fields = tuple(
            f for f in fields if f.value.strip() and is_safe_prefill_field(f)
        )
        if not safe_fields:
            return set(), ""
        with self._lock:
            worker = self._workers.get(session_id)
        if worker is None:
            return set(), "Preview mode — use Copy below for each detail."
        return worker.prefill(safe_fields)

    def close_session(self, session_id: str) -> bool:
        with self._lock:
            worker = self._workers.pop(session_id, None)
        if worker is not None:
            worker.close()
            return True
        return False

    def close_all_sessions(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.close()


_DEFAULT_RUNTIME = BrowserCopilotRuntime()
atexit.register(_DEFAULT_RUNTIME.close_all_sessions)


def get_default_browser_runtime() -> BrowserCopilotRuntime:
    return _DEFAULT_RUNTIME


def answer_portal_step_question(
    session: BrowserSessionState,
    question: str,
    gateway: AIGateway | None = None,
    decisions_client: DecisionsClient | None = None,
) -> BrowserHelperAskResponse:
    """Explain the current gov.in portal step in plain English while refusing CAPTCHA/OTP bypass."""
    current = (
        session.steps[session.current_step_index]
        if 0 <= session.current_step_index < len(session.steps)
        else session.steps[-1]
    )
    snap = session.last_page_snapshot
    page_context = (
        f"{snap.title} {snap.text_excerpt}" if snap is not None else ""
    )
    verdict = check_browser_safety(
        question=question,
        page_context=page_context,
        client=decisions_client,
    )
    if verdict.reason.startswith("ai_"):
        # The safety check could not run, so give only the built-in steps for this page.
        return BrowserHelperAskResponse(
            session_id=session.session_id,
            step_title=current.title,
            answer=(
                f"{verdict.plain_english_message} "
                f"{current.plain_english_instruction} {current.dead_end_tip}"
            ).strip(),
            mode="ai_paused",
            ai_cost_inr=Decimal("0.00"),
        )
    if verdict.blocked:
        return BrowserHelperAskResponse(
            session_id=session.session_id,
            step_title=current.title,
            answer=verdict.plain_english_message,
            mode="safety_policy_guard",
            ai_cost_inr=verdict.ai_cost_inr,
        )

    snap_line = (
        f"Live Page: {snap.title} ({snap.url}) — {snap.text_excerpt[:500]}"
        if snap is not None
        else "No live page snapshot captured yet."
    )

    gw = gateway or AIGateway()
    if gw.offline_mode:
        answer = f"{current.plain_english_instruction} {current.dead_end_tip}".strip()
        valued_fields = [f for f in current.fields_to_fill if f.value.strip()]
        if valued_fields:
            fields_text = ", ".join(f"{f.label}: {f.value}" for f in valued_fields)
            answer = f"{answer} Details for this step: {fields_text}."
        return BrowserHelperAskResponse(
            session_id=session.session_id,
            step_title=current.title,
            answer=answer,
            mode="offline_grounded_guide",
            ai_cost_inr=Decimal("0.00"),
        )

    system_prompt = (
        "You are Lemon's calm Indian D2C website guide. Answer in 3-4 short plain-English sentences. "
        "Never instruct the founder to bypass picture codes, OTPs, Aadhaar checks, passwords, or DSC checks. "
        "Quote only values shown for this step and page below."
    )
    user_prompt = (
        f"Website: {session.portal_title} ({session.portal_url})\n"
        f"Founder Goal: {session.custom_goal or 'Standard workflow'}\n"
        f"Current Step: {current.title} ({current.kind.value})\n"
        f"Instruction: {current.plain_english_instruction}\n"
        f"Tip: {current.dead_end_tip}\n"
        f"Checks before starting: {'; '.join(session.preflight_warnings) or 'None'}\n"
        f"{snap_line}\n"
        f"Details for this step: {[(f.label, f.value) for f in current.fields_to_fill if f.value.strip()]}\n"
        f"Founder Question: {question}"
    )
    try:
        resp = gw.complete(
            user_prompt, system=system_prompt, timeout_s=60.0, feature="browser_helper"
        )
        cost = Decimal(str(resp.cost_inr)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return BrowserHelperAskResponse(
            session_id=session.session_id,
            step_title=current.title,
            answer=resp.text.strip(),
            mode=f"live_{resp.model}",
            ai_cost_inr=cost,
        )
    except Exception as exc:
        why = exc.message_for("help") if isinstance(exc, guard.AIError) else ""
        return BrowserHelperAskResponse(
            session_id=session.session_id,
            step_title=current.title,
            answer=(
                f"{why} {current.plain_english_instruction} {current.dead_end_tip}".strip()
            ),
            mode="grounded_fallback",
            ai_cost_inr=Decimal("0.00"),
        )
