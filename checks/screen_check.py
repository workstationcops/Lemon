"""Open every page of Lemon in a real browser and look for what a founder would trip over.

    uv run python -m checks.screen_check                    # prints the problems, fails when any
    uv run python -m checks.screen_check --pictures FOLDER  # also saves a picture of every page
    uv run python -m checks.screen_check --bills 1000       # the same pages in a very full Lemon

It runs on a throwaway folder with the made-up brand's month, never on real books. It looks for
text that is cut off, buttons that something covers, a month that is shown twice and pages with
more than one main button. It also opens the windows, the chat and the popup messages,
changes the books behind an open page, and answers several bills at once.
"""

from __future__ import annotations

import argparse
import re
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from checks.sandbox import enter

MONTH = "December 2026"
SLOW = 3.0  # seconds a page may take to open
SIZES = {"wide": (1440, 900), "laptop": (1211, 800), "narrow": (1100, 760), "small": (720, 900)}
PAGES = {
    "home": "/",
    "todo": "/?nav=todo",
    "month": "/?nav=money",
    "filing": "/?nav=money&tab=filing",
    "tds": "/?nav=money&tab=tds",
    "setup-business": "/?nav=setup",
    "setup-accounts": "/?nav=setup&section=connections",
    "setup-uploads": "/?nav=setup&section=uploads",
    "setup-ai": "/?nav=setup&section=ai",
    "setup-ca": "/?nav=setup&section=ca",
    "setup-backup": "/?nav=setup&section=preferences",
}

# Things a founder opens on top of a page: a window, a menu, the chat, a popup message.
# Each one is a page, the words to press there, and whether only the opened window counts.
SCENES: dict[str, tuple[str, str, bool]] = {
    "window-add-files": ("/", "Add files", True),
    "window-bill": ("/?nav=money", "Rao & Shah Chartered Accountants", True),
    "window-pay-check": ("/?nav=money&tab=tds", "Check before you pay a supplier", True),
    "window-price": ("/?nav=money", "More tools > Check a price or discount", True),
    "window-invoice": ("/?nav=money", "More tools > Create a GST invoice", True),
    "window-ads": ("/?nav=money", "More tools > Ads and foreign software tax", True),
    "window-brand": ("/?nav=money", "More tools > Start a new brand", True),
    "window-website": ("/?nav=money", "More tools > Help me on a government website", True),
    "window-codes": ("/?nav=money", "Product tax codes", True),
    "chat-home": ("/", "Ask Lemon", False),
    "chat-todo": ("/?nav=todo", "Ask Lemon", False),
    "chat-month": ("/?nav=money", "Ask Lemon", False),
    # The first takes a bill out of the books, the second books it again.
    "popup-month": ("/?nav=money", "Undo", False),
    "popup-todo": ("/?nav=todo", "Book bill again", False),
    "popup-setup": ("/?nav=setup", "Your Business > Save business details", False),
}

# Runs in the page. Every list holds plain words that name the thing that is wrong.
LOOK = r"""
([month, onlyWindow]) => {
  const windows = [...document.querySelectorAll('dialog[open], [role="dialog"], [role="menu"]')];
  const root = onlyWindow && windows.length ? windows[windows.length - 1] : document.body;
  const shown = (el) => {
    const box = el.getBoundingClientRect();
    const css = getComputedStyle(el);
    return box.width > 2 && box.height > 2 && css.visibility !== 'hidden' && css.opacity !== '0';
  };
  const words = (el) => (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 70);
  const texts = (el) =>
    [...el.childNodes].filter((node) => node.nodeType === 3 && node.textContent.trim());
  const inMenu = (el) => Boolean(el.closest('nav, [role="navigation"], aside'));
  const all = [...root.querySelectorAll('*')].filter(shown);

  // Text is cut when its letters reach past a parent that hides what sticks out. What can be
  // scrolled into view is not cut.
  const hiddenBy = (el, box) => {
    let across = true;
    let down = true;
    for (let up = el; up && up !== document.documentElement; up = up.parentElement) {
      const css = getComputedStyle(up);
      const edge = up.getBoundingClientRect();
      if (edge.width <= 2 || edge.height <= 2) return '';
      if (['auto', 'scroll'].includes(css.overflowX)) across = false;
      if (['auto', 'scroll'].includes(css.overflowY)) down = false;
      const hides = (value) => ['hidden', 'clip'].includes(value);
      // A hair too narrow is enough for a browser to end the words with "…".
      const spare = css.textOverflow === 'ellipsis' ? 0.05 : 1.5;
      if (across && hides(css.overflowX) && (box.right > edge.right + spare || box.left < edge.left - 1.5))
        return 'cut off';
      if (down && hides(css.overflowY) && box.bottom > edge.bottom + 4 && box.top < edge.bottom)
        return 'cut off below';
      if (css.position === 'fixed') break;
    }
    return across && box.right > innerWidth + 1 ? 'off the edge' : '';
  };
  const cut = [];
  for (const el of all) {
    for (const node of texts(el)) {
      const range = document.createRange();
      range.selectNodeContents(node);
      const how = hiddenBy(el, range.getBoundingClientRect());
      if (how) cut.push(how + ': ' + words(el));
    }
    if (el.matches('input, textarea') && el.placeholder && !el.value) {
      const css = getComputedStyle(el);
      const pen = document.createElement('canvas').getContext('2d');
      pen.font = css.font;
      const room = el.clientWidth - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight);
      if (el.matches('input') && pen.measureText(el.placeholder).width > room + 1)
        cut.push('cut off hint: ' + el.placeholder);
    }
  }
  for (const el of all) {
    const css = getComputedStyle(el);
    if (['auto', 'scroll'].includes(css.overflowX) && el.scrollWidth > el.clientWidth + 2 && !el.matches('input'))
      cut.push('scrolls sideways: ' + words(el).split('\n')[0]);
  }

  const inView = (el, x, y) => {
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false;
    for (let up = el.parentElement; up; up = up.parentElement) {
      if (getComputedStyle(up).overflowY === 'visible') continue;
      const edge = up.getBoundingClientRect();
      if (x < edge.left || x > edge.right || y < edge.top || y > edge.bottom) return false;
    }
    return true;
  };
  const buttons = all.filter((el) => el.matches('button, a, [role="button"], [role="tab"]'));
  const covered = [];
  for (const el of buttons) {
    const box = el.getBoundingClientRect();
    for (const part of [0.1, 0.5, 0.9]) {
      const x = box.left + box.width * part;
      const y = box.top + box.height / 2;
      const top = inView(el, x, y) && document.elementFromPoint(x, y);
      if (top && !el.contains(top) && !top.contains(el)) {
        covered.push(words(el) + ' (under: ' + words(top).split('\n')[0] + ')');
        break;
      }
    }
  }
  const months = all
    .filter((el) => texts(el).length)
    .filter((el) => !inMenu(el) && el.innerText && el.innerText.includes(month))
    .map(words);
  const main = buttons
    .filter((el) => el.dataset.variant === 'primary' || /\bprimary\b/.test(el.className))
    .map(words);
  return {cut: [...new Set(cut)], covered, months, main};
}
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def made_up_lemon(files: Path) -> Iterator[str]:
    """Lemon with an empty throwaway folder, and the made-up brand's files ready in `files`."""
    enter()
    import uvicorn

    from checks.fixed_day import today_is
    from checks.made_up_month import BRAND, BRAND_GSTIN, messy_folder, pages, recorded_answers
    from src.api.deps import get_workspace_store
    from src.schema import BrandProfileUpdateRequest

    for name, (data, _) in messy_folder().items():
        (files / name).write_bytes(data)
    get_workspace_store().update_brand_profile(
        BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=BRAND_GSTIN, brand_state="MH")
    )
    with today_is(date(2026, 12, 20)), recorded_answers(pages()):
        from src.api.main import app

        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def _add_many_bills(count: int) -> None:
    """Fill the open Lemon with a year of made-up bills, with every kind of trouble among them."""
    from fastapi.testclient import TestClient

    from checks.evals.suites.thousand_bills import same_dollar_rate, stand_in_reader
    from checks.evals.suites.whole_month import add_folder
    from checks.made_up_bills import thousand_bills
    from src.api.main import app

    bills = thousand_bills(count)
    with stand_in_reader(bills), same_dollar_rate():
        add_folder(TestClient(app), {one.name: one.data for one in bills})


def _settle(page: Any) -> None:
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)


def _add_the_folder(page: Any, base: str, files: Path) -> None:
    page.goto(base)
    _settle(page)
    page.get_by_role("button", name="Add files").first.click()
    page.locator('input[type="file"][multiple]').first.set_input_files(
        [str(one) for one in sorted(files.iterdir())]
    )
    page.get_by_role("button", name="Done").wait_for(timeout=120_000)
    _settle(page)


def _press(page: Any, words: str) -> None:
    """Press what stands on the screen, one after the other. A small window hides the menu."""
    if words == "Book bill again":
        page.get_by_text(re.compile("^You took out the .* bill$")).first.click()
        page.wait_for_timeout(300)
        page.get_by_role("button", name="Approve & save").last.click()
    else:
        for word in words.split(" > "):
            found = page.get_by_text(word, exact=True).filter(visible=True)
            if word == "Ask Lemon" and found.count() == 0:
                page.get_by_role("button", name=re.compile("menu|navigation", re.IGNORECASE)).first.click()
                page.wait_for_timeout(300)
            found.first.click()
    # Long enough for a popup to come in, short enough for it to be still there.
    page.wait_for_timeout(1500)


def _figure(page: Any, words: str) -> str:
    """The text of the smallest part of the page that has these words in it."""
    return str(page.get_by_text(re.compile(words)).first.inner_text())


def _open_folded(page: Any) -> None:
    """Open every "Details" on the page, so what is inside is looked at too."""
    page.evaluate(
        """() => [...document.querySelectorAll('[aria-expanded="false"]')]
            .filter((el) => !el.closest('nav, aside') && !el.matches('[aria-haspopup]'))
            .filter((el) => el.getAttribute('role') !== 'combobox' && el.offsetWidth > 200)
            .forEach((el) => el.click())"""
    )
    page.wait_for_timeout(600)


def _return_figures(page: Any) -> str:
    text = str(page.locator("body").inner_text())
    return text[text.index("GST to pay in cash") : text.index("Credit left for next month")]


def try_it(page: Any, base: str, pictures: Path | None = None) -> list[str]:
    """Change the books behind the open page, and answer three bills at once."""
    from src.api.deps import get_workspace_store
    from src.schema import PurchaseBillDraft

    store = get_workspace_store()
    problems: list[str] = []

    def expect(what: str, is_right: bool) -> None:
        if not is_right:
            problems.append(f"try it: {what}")

    def come_back() -> None:
        # The founder returns to the window. Nothing else happens on the page.
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(2500)
        _settle(page)

    def one_booked(name: str) -> str:
        bills = store.get_workspace_state().verified_bills
        return next(bill.bill_id for bill in bills if name in bill.result.vendor_name)

    page.set_viewport_size({"width": 1211, "height": 800})
    page.evaluate("localStorage.clear()")
    accountant = one_booked("Rao & Shah")

    page.goto(base)
    _settle(page)
    before = _figure(page, "Lemon booked")
    courier = one_booked("Quickroad")
    store.undo_booked_bill(courier)
    come_back()
    expect(f"Home still says {before!r}", _figure(page, "Lemon booked") != before)

    page.goto(base + "/?nav=money&tab=tds")
    _settle(page)
    tds = page.locator("h3").first.inner_text()
    store.undo_booked_bill(accountant)
    come_back()
    expect(f"TDS still says {tds}", page.locator("h3").first.inner_text() != tds)

    page.goto(base + "/?nav=money&tab=filing")
    _settle(page)
    page.get_by_role("button", name="Continue to supplier bills").click()
    page.get_by_role("button", name="Continue to return").click()
    page.get_by_text("Credit from suppliers", exact=True).wait_for()
    _settle(page)
    figures = _return_figures(page)
    store.delete_purchase_bill(one_booked("Facebook"))
    come_back()
    page.get_by_text("Credit from suppliers", exact=True).wait_for()
    expect(f"the GST return still says {figures!r}", _return_figures(page) != figures)

    # Text that is being typed stays when the page refreshes under it.
    page.goto(base + "/?nav=todo")
    _settle(page)
    page.get_by_text(re.compile("^You took out the Rao")).first.click()
    page.get_by_text("Edit other bill details", exact=True).click()
    field = page.get_by_label("Invoice number").first
    field.fill("TYPED-77")
    store.delete_purchase_bill(one_booked("Razorpay"))
    come_back()
    expect("a refresh emptied a field", field.input_value() == "TYPED-77")

    for number, name in enumerate(("Hill Station Diner", "Harbour Cafe", "Coast Kitchen")):
        store.save_purchase_bill(
            PurchaseBillDraft(
                vendor_name=name,
                vendor_gstin=("27AABCG5544H1ZM", "27AABCP3322K1ZI", "27AAFFR3304G1ZH")[number],
                invoice_no=f"D/{number}",
                invoice_date=date(2026, 12, 14),
                hsn_or_sac="996331",
                description="Dinner",
                sec_17_5_hint=True,
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("25.00"),
                sgst=Decimal("25.00"),
                total_amount=Decimal("1050.00"),
                confidence=Decimal("0.98"),
                company_on_bill=False,
                buyer_gstin_on_bill=False,
            )
        )
    page.goto(base + "/?nav=todo")
    _settle(page)
    page.get_by_text(re.compile("Harbour Cafe")).first.click()
    if pictures:
        page.screenshot(path=str(pictures / "same-question.png"))
    expect("no list of the same question", page.get_by_text("2 more bills have").count() == 1)
    page.get_by_role("checkbox", name=re.compile("Coast Kitchen")).click()
    page.get_by_role("button", name=re.compile(r"\(2 bills\)$")).click()
    page.get_by_text("Saved 2 bills.").first.wait_for()
    _settle(page)
    waiting = {bill.result.vendor_name for bill in store.get_workspace_state().pending_bills}
    expect(f"these still wait: {waiting}", "Coast Kitchen" in waiting)
    expect(f"these still wait: {waiting}", not waiting & {"Hill Station Diner", "Harbour Cafe"})
    return problems


def look(pictures: Path | None, *, only_try: bool = False, bills: int = 0) -> list[str]:
    from playwright.sync_api import sync_playwright

    problems: list[str] = []
    with (
        tempfile.TemporaryDirectory() as folder,
        made_up_lemon(Path(folder)) as base,
        sync_playwright() as pw,
    ):
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _add_the_folder(page, base, Path(folder))
        if bills:
            _add_many_bills(bills)
        slowest: dict[str, float] = {}
        for size, (width, height) in ({} if only_try else SIZES).items():
            page.set_viewport_size({"width": width, "height": height})
            page.evaluate("localStorage.clear()")
            for name, path in PAGES.items():
                start = time.perf_counter()
                page.goto(base + path)
                page.wait_for_load_state("networkidle")
                # The browser calls a page quiet after half a second without any request.
                taken = time.perf_counter() - start - 0.5
                slowest[name] = max(taken, slowest.get(name, 0.0))
                _settle(page)
                if pictures:
                    page.screenshot(path=str(pictures / f"{name}-{size}.png"))
                seen = page.evaluate(LOOK, [MONTH, False])
                problems.extend(_problems(f"{name}, {size}", seen, size))
                _open_folded(page)
                seen = page.evaluate(LOOK, [MONTH, False])
                # A closed list of months may name the month, and a form has its own button.
                opened = {**seen, "months": [], "main": []}
                problems.extend(_problems(f"{name} opened, {size}", opened, size))
            for name, (path, press, only_window) in SCENES.items():
                # Lemon remembers that the chat was open. Every scene starts with it closed.
                page.evaluate("localStorage.clear()")
                page.goto(base + path)
                _settle(page)
                _press(page, press)
                if pictures:
                    page.screenshot(path=str(pictures / f"{name}-{size}.png"))
                seen = page.evaluate(LOOK, [MONTH, only_window])
                # The month of a page is looked at above, without anything on top of it.
                problems.extend(_problems(f"{name}, {size}", {**seen, "months": []}, size))
        if slowest:
            print("Slowest opening:", ", ".join(f"{k} {v:.1f} s" for k, v in slowest.items()))
        problems += [f"{name}: took {taken:.1f} s to open" for name, taken in slowest.items() if taken > SLOW]
        if not bills:
            problems.extend(try_it(page, base, pictures))
        browser.close()
    return problems


def _problems(where: str, seen: dict[str, list[str]], size: str) -> list[str]:
    # The left menu names the month. A small window has no menu, so the page names it once.
    # The page with saved files says which month each file belongs to.
    allowed = 99 if where.startswith("setup-uploads") else 1 if size == "small" else 0
    # The arrow that sends a chat question belongs to its text box, not to the page.
    main = [one for one in seen["main"] if one != "Send"]
    return [
        *(f"{where}: {one}" for one in seen["cut"]),
        *(f"{where}: covered: {one!r}" for one in seen["covered"]),
        *([f"{where}: month again: {seen['months']}"] if len(seen["months"]) > allowed else []),
        *([f"{where}: main buttons: {main}"] if len(main) > 1 else []),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pictures", type=Path)
    parser.add_argument("--only-try", action="store_true", help="skip the pages")
    parser.add_argument("--bills", type=int, default=0, help="add this many made-up bills first")
    args = parser.parse_args(argv)
    if args.pictures:
        args.pictures.mkdir(parents=True, exist_ok=True)
    problems = look(args.pictures, only_try=args.only_try, bills=args.bills)
    print("\n".join(problems) or "No problems on any page.")
    if args.only_try:
        return 1 if problems else 0
    print(f"{len(PAGES)} pages and {len(SCENES)} windows, menus and popups at {len(SIZES)} sizes, {len(problems)} problems.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
