"""The browser window Lemon uses: one visible window with its own saved profile.

Playwright only works on the thread that started it, so one worker thread owns this object.
The profile is separate from the founder's own browser. Sign-ins stay in it until everything
is erased in Setup.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.ai.browser_copilot import detect_local_browsers, validate_public_web_url
from src.ai.browser_rules import hide_private_numbers, is_same_site, secret_in, site_name

logger = logging.getLogger(__name__)

MAX_ELEMENTS = 160
TEXT_PART_CHARS = 7000
_ACTION_MS = 7000
_LOAD_MS = 25000
# Files that run when they are opened are not kept.
_PROGRAM_FILES = frozenset(
    ".exe .msi .bat .cmd .com .scr .ps1 .vbs .js .jse .wsf .hta .lnk .reg .jar .app .dmg .pkg "
    ".command .sh .apk .iso .dll".split()
)

# Finds what a person could press or fill in, numbers it, and says what it is called.
_COLLECT_JS = r"""
([start, limit]) => {
  const clean = (text, max = 90) => (text || '').replace(/\s+/g, ' ').trim().slice(0, max);
  const roots = [document];
  for (let i = 0; i < roots.length && roots.length < 200; i++) {
    for (const el of roots[i].querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
  }
  const all = (selector) => roots.flatMap((root) => [...root.querySelectorAll(selector)]);
  for (const el of all('[data-lemon-id]')) el.removeAttribute('data-lemon-id');
  const shown = (el) => {
    const box = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return box.width > 1 && box.height > 1 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const labelOf = (el) => {
    const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map((id) => el.getRootNode().getElementById?.(id)?.innerText || '').join(' ');
    const labels = el.labels ? [...el.labels].map((l) => l.innerText).join(' ') : '';
    const picture = el.querySelector?.('img[alt], svg[aria-label]');
    const isButton = el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(el.type);
    const tries = [el.getAttribute('aria-label'), by, labels,
      isButton ? el.value : '', /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) ? '' : el.innerText,
      el.getAttribute('placeholder'), el.getAttribute('title'),
      picture?.getAttribute('alt') || picture?.getAttribute('aria-label'), el.getAttribute('name')];
    return clean(tries.find((t) => clean(t)));
  };
  const wanted = 'a[href], button, input, select, textarea, summary, [contenteditable=""], ' +
    '[contenteditable="true"], [role="button"], [role="link"], [role="tab"], [role="menuitem"], ' +
    '[role="option"], [role="checkbox"], [role="radio"], [role="switch"], [role="combobox"], ' +
    '[role="textbox"], [role="searchbox"], [onclick]';
  const found = [];
  for (const el of all(wanted)) {
    const type = (el.type || '').toLowerCase();
    if (type === 'hidden' || (!shown(el) && !['checkbox', 'radio'].includes(type))) continue;
    if (el.tagName === 'LABEL') continue;
    const box = el.getBoundingClientRect();
    const isField = /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) || el.isContentEditable;
    const form = el.form || el.closest?.('form');
    found.push({
      el, inView: box.bottom > 0 && box.top < innerHeight && box.right > 0 && box.left < innerWidth,
      tag: el.tagName.toLowerCase(), type, role: el.getAttribute('role') || '', name: labelOf(el),
      hints: isField ? [el.getAttribute('name'), el.id, el.getAttribute('placeholder'),
        el.getAttribute('aria-label')].map((t) => clean(t, 60)).filter(Boolean) : [],
      autocomplete: el.getAttribute('autocomplete') || '',
      editable: Boolean(el.isContentEditable),
      value: isField && type !== 'password' ? clean(el.isContentEditable ? el.innerText : el.value, 80) : '',
      checked: Boolean(el.checked) || el.getAttribute('aria-checked') === 'true',
      disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true',
      options: el.tagName === 'SELECT' ? [...el.options].slice(0, 40).map((o) => clean(o.text, 50)) : [],
      href: el.tagName === 'A' ? el.href : '',
      inForm: Boolean(form), formSends: (form?.method || '').toLowerCase() === 'post',
      submits: (el.tagName === 'BUTTON' && type === 'submit' || type === 'submit' || type === 'image')
        && (form?.method || '').toLowerCase() === 'post',
    });
  }
  found.sort((a, b) => Number(b.inView) - Number(a.inView));
  return found.slice(0, limit).map(({el, ...item}, index) => {
    el.setAttribute('data-lemon-id', String(start + index));
    return {id: start + index, ...item};
  });
}
"""


class WindowClosed(Exception):
    """The founder closed the browser window."""


class PageProblem(Exception):
    """An action did not work. The message goes to AI and to the step list."""


@dataclass(frozen=True)
class PageElement:
    id: int
    kind: str  # link, button, field, choice, tick box, file
    name: str
    secret: str = ""  # what the founder must type themselves here
    value: str = ""
    options: tuple[str, ...] = ()
    href: str = ""
    is_checked: bool = False
    is_disabled: bool = False
    is_search: bool = False
    is_in_view: bool = True
    submits: bool = False
    form_sends: bool = False

    def line(self) -> str:
        """How this looks to AI. What is typed in a secret field is never part of it."""
        parts = [f'[{self.id}] {self.kind} "{self.name or "no name"}"']
        if self.secret:
            parts.append("(only the founder may fill this)")
        elif self.value:
            parts.append(f'holds "{self.value}"')
        if self.options:
            parts.append(f"options: {' | '.join(self.options)}")
        if self.kind == "tick box":
            parts.append("ticked" if self.is_checked else "not ticked")
        if self.is_disabled:
            parts.append("(greyed out)")
        if not self.is_in_view:
            parts.append("(further down)")
        return " ".join(parts)


@dataclass(frozen=True)
class PageView:
    url: str
    title: str
    text: str
    elements: tuple[PageElement, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def parts(self) -> int:
        return max(1, -(-len(self.text) // TEXT_PART_CHARS))

    def part(self, number: int) -> str:
        start = (max(1, min(number, self.parts)) - 1) * TEXT_PART_CHARS
        return self.text[start : start + TEXT_PART_CHARS]

    def element(self, element_id: int) -> PageElement | None:
        return next((item for item in self.elements if item.id == element_id), None)


def _kind(raw: dict[str, Any]) -> str:
    tag, kind, role = raw["tag"], raw["type"], raw["role"]
    if kind == "file":
        return "file"
    if kind in {"checkbox", "radio"} or role in {"checkbox", "radio", "switch"}:
        return "tick box"
    if tag == "select":
        return "choice"
    if kind in {"submit", "button", "reset", "image"}:
        return "button"
    if tag in {"input", "textarea"} or raw["editable"] or role in {"textbox", "searchbox"}:
        return "field"
    return "link" if tag == "a" or role == "link" else "button"


def element_from(raw: dict[str, Any]) -> PageElement:
    kind = _kind(raw)
    hints = [str(hint) for hint in raw["hints"]]
    is_field = kind in {"field", "choice"}
    secret = (
        secret_in(raw["name"], *hints, field_type=raw["type"], autocomplete=raw["autocomplete"])
        if is_field
        else ""
    )
    return PageElement(
        id=int(raw["id"]),
        kind=kind,
        name=hide_private_numbers(str(raw["name"])),
        secret=secret,
        value="" if secret or not is_field else hide_private_numbers(str(raw["value"])),
        options=tuple(raw["options"]),
        href=str(raw["href"]),
        is_checked=bool(raw["checked"]),
        is_disabled=bool(raw["disabled"]),
        is_search=(
            raw["type"] == "search"
            or raw["role"] == "searchbox"
            or any(re.search(r"\b(search|q|query|find)\b", hint.lower()) for hint in (raw["name"], *hints))
        ),
        is_in_view=bool(raw["inView"]),
        submits=bool(raw["submits"]),
        form_sends=bool(raw["formSends"]),
    )


@dataclass
class BrowserWindow:
    """Open pages, read them, and press or fill one thing at a time."""

    profile_dir: Path
    downloads_dir: Path
    is_headless: bool = False
    check_url: Callable[[str], str] = validate_public_web_url
    _pw: Any = None
    _context: Any = None
    _page: Any = None
    _where: dict[int, Any] = field(default_factory=dict)
    _notes: list[str] = field(default_factory=list)
    _waiting_downloads: list[Any] = field(default_factory=list)
    # While the founder is at work in the window, its questions are theirs to answer.
    is_founders_turn: bool = False
    _accept_dialogs: bool = False

    # -- opening and closing ---------------------------------------------------------------

    def open(self) -> None:
        if self.is_open:
            return
        from playwright.sync_api import sync_playwright

        self.close()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.chmod(0o700)  # it holds the sign-ins
        self._pw = sync_playwright().start()
        channels = {"chrome": "chrome", "msedge": "msedge", "chromium": None}
        problem: Exception | None = None
        for name in detect_local_browsers():
            options: dict[str, Any] = {"channel": channels[name]} if channels[name] else {}
            try:
                self._context = self._pw.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    headless=self.is_headless,
                    # Playwright switches the browser's own protection off unless told not to.
                    chromium_sandbox=True,
                    accept_downloads=True,
                    no_viewport=not self.is_headless,
                    args=["--window-size=1280,900"],
                    **options,
                )
                break
            except Exception as exc:  # noqa: BLE001 - try the next browser on this computer
                logger.warning("%s did not open: %s", name, type(exc).__name__)
                problem = exc
        if self._context is None:
            self.close()
            raise PageProblem("Lemon could not open a browser window on this computer.") from problem
        self._context.on("page", self._take_page)
        self._take_page(self._context.pages[0] if self._context.pages else self._context.new_page())

    @property
    def is_open(self) -> bool:
        if self._context is None:
            return False
        try:
            return any(not page.is_closed() for page in self._context.pages)
        except Exception:  # noqa: BLE001 - a closed window raises on every call
            return False

    def close(self) -> None:
        for thing, action in ((self._context, "close"), (self._pw, "stop")):
            if thing is not None:
                try:
                    getattr(thing, action)()
                except Exception as exc:  # noqa: BLE001 - the founder may have closed it first
                    logger.debug("Browser clean-up skipped: %s", type(exc).__name__)
        self._context = self._page = self._pw = None

    def _take_page(self, page: Any) -> None:
        self._page = page
        page.on("dialog", self._on_dialog)
        page.on("download", self._waiting_downloads.append)

    def _on_dialog(self, dialog: Any) -> None:
        if self.is_founders_turn:
            return
        self._notes.append(f'The page asked: "{dialog.message[:200]}"')
        if self._accept_dialogs:
            dialog.accept()
        else:
            dialog.dismiss()

    def _live_page(self) -> Any:
        if not self.is_open:
            raise WindowClosed
        if self._page is None or self._page.is_closed():
            self._page = [page for page in self._context.pages if not page.is_closed()][-1]
        return self._page

    def show(self) -> None:
        self._live_page().bring_to_front()

    def pump(self, wait_ms: int = 100) -> None:
        """Let the browser report what happened, such as a closed window or a new tab."""
        try:
            self._live_page().wait_for_timeout(wait_ms)
        except WindowClosed:
            raise
        except Exception as exc:
            if not self.is_open:
                raise WindowClosed from exc
            logger.debug("Browser pause skipped: %s", type(exc).__name__)
        self._keep_downloads()

    # -- reading ---------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return str(self._live_page().url or "")

    def read(self, is_allowed: Callable[[str], bool]) -> PageView:
        """The page as text and numbered parts. Boxes from other websites are left out."""
        page = self._live_page()
        site = site_name(page.url)
        texts: list[str] = []
        elements: list[PageElement] = []
        self._where = {}
        notes, self._notes = self._notes, []
        for frame in page.frames[:12]:
            host = site_name(frame.url)
            is_own = frame == page.main_frame or not host or is_same_site(host, site)
            if not is_own and not is_allowed(host):
                continue
            try:
                raw = frame.evaluate(_COLLECT_JS, [len(elements) + 1, MAX_ELEMENTS - len(elements)])
                text = str(frame.evaluate("document.body ? document.body.innerText : ''") or "")
            except Exception as exc:  # noqa: BLE001 - a part that is still loading
                logger.debug("A part of the page could not be read: %s", type(exc).__name__)
                continue
            for item in raw:
                element = element_from(item)
                elements.append(element)
                self._where[element.id] = frame
            texts.append(re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", text)).strip())
        try:
            title = str(page.title() or "")
        except Exception:  # noqa: BLE001 - the page is changing
            title = ""
        return PageView(
            url=page.url,
            title=hide_private_numbers(title)[:200],
            text=hide_private_numbers("\n".join(texts)),
            elements=tuple(elements),
            notes=tuple(notes),
        )

    def picture(self) -> bytes:
        try:
            return bytes(
                self._live_page().screenshot(type="jpeg", quality=55, scale="css", timeout=5000)
            )
        except WindowClosed:
            raise
        except Exception as exc:  # noqa: BLE001 - a missing picture must not stop the work
            logger.debug("No picture of the page: %s", type(exc).__name__)
            return b""

    # -- doing -----------------------------------------------------------------------------

    def go(self, url: str) -> None:
        safe_url = self.check_url(url)
        self._try(
            lambda page: page.goto(safe_url, wait_until="domcontentloaded", timeout=_LOAD_MS),
            f"{site_name(safe_url)} did not open.",
        )

    def leave(self) -> None:
        self._try(lambda page: page.goto("about:blank"), "The page could not be left.")

    def back(self) -> None:
        self._try(
            lambda page: page.go_back(wait_until="domcontentloaded", timeout=_LOAD_MS),
            "There is no page to go back to.",
        )

    def scroll(self, is_up: bool = False) -> None:
        self._try(
            lambda page: page.evaluate(f"window.scrollBy(0, innerHeight * {'-0.85' if is_up else '0.85'})"),
            "The page did not scroll.",
        )

    def press(self, element: PageElement, *, is_permitted: bool = False) -> None:
        def act(_page: Any) -> None:
            place = self._find(element)
            if element.kind != "tick box":
                place.click(timeout=_ACTION_MS)
                return
            try:
                place.click(timeout=2000)
            except Exception:  # noqa: BLE001 - many sites draw their own box over the real one
                place.evaluate("box => box.click()")

        self._accept_dialogs = is_permitted
        try:
            self._try(act, f'"{element.name}" could not be pressed.')
        finally:
            self._accept_dialogs = False

    def fill(self, element: PageElement, text: str, *, press_enter: bool = False) -> None:
        def act(_page: Any) -> None:
            place = self._find(element)
            place.fill(text, timeout=_ACTION_MS)
            if press_enter:
                place.press("Enter", timeout=_ACTION_MS)

        self._try(act, f'"{element.name}" could not be filled in.')

    def choose(self, element: PageElement, option: str) -> None:
        self._try(
            lambda _page: self._find(element).select_option(label=option, timeout=_ACTION_MS),
            f'"{element.name}" has no option "{option}".',
        )

    def _find(self, element: PageElement) -> Any:
        frame = self._where.get(element.id)
        if frame is None:
            raise PageProblem("That part of the page is gone.")
        return frame.locator(f'[data-lemon-id="{element.id}"]').first

    def _try(self, act: Callable[[Any], Any], problem: str) -> None:
        page = self._live_page()
        try:
            act(page)
        except PageProblem:
            raise
        except Exception as exc:
            if not self.is_open:
                raise WindowClosed from exc
            logger.debug("Browser action failed: %s", type(exc).__name__)
            raise PageProblem(problem) from exc
        self._settle()

    def _settle(self) -> None:
        """Give the page a moment to react, and follow it into a new tab."""
        self.pump(500)
        page = self._live_page()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
            page.wait_for_load_state("networkidle", timeout=2500)
        except Exception as exc:  # noqa: BLE001 - busy pages are never quiet
            logger.debug("Page is still busy: %s", type(exc).__name__)
        self._keep_downloads()

    def _keep_downloads(self) -> None:
        while self._waiting_downloads:
            download = self._waiting_downloads.pop(0)
            name = re.sub(r"[^\w .()-]+", "_", Path(str(download.suggested_filename)).name).strip(". ")
            name = name[-120:] or "download"
            if Path(name).suffix.lower() in _PROGRAM_FILES:
                download.cancel()
                self._notes.append(f"The page sent a program, {name}. Lemon did not keep it.")
                continue
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
            target = self.downloads_dir / name
            number = 2
            while target.exists():
                target = self.downloads_dir / f"{Path(name).stem} ({number}){Path(name).suffix}"
                number += 1
            try:
                download.save_as(str(target))
            except Exception as exc:  # noqa: BLE001 - a broken download is reported, not fatal
                logger.debug("Download failed: %s", type(exc).__name__)
                self._notes.append(f"The file {name} could not be downloaded.")
            else:
                self._notes.append(f"Saved the file {target.name} in Downloads, folder Lemon.")
