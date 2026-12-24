"""Paid and only on request: does the real photo reader get blurred bills right, and what does it cost?

    uv run python -m checks.live_scan_trial --photos 10 --spend 5

The bills are invented, the books are thrown away, and the reader is the one Lemon really uses,
with the key saved on this computer. ``--spend`` is a hard stop in rupees for everything ever paid
with this ``--folder``. Every answer is kept there, so a later look at the figures costs nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PIL import ImageFont

from checks.bill_pages import DESIGNS, as_photo
from checks.evals.suites import thousand_bills as thousand_bills_suite
from checks.evals.suites.thousand_bills import Graded, grade, same_dollar_rate
from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_bills import TODAY, MadeUpBill, thousand_bills
from src.ai import guard
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway

FONTS = (
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Verdana.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
BLUR = (0.8, 1.6, 2.4, 3.2)  # from a good phone photo to one that is hard to read


def font_with_rupee_sign() -> str:
    for name in FONTS:
        if Path(name).exists():
            font = ImageFont.truetype(name, 40)
            if bytes(font.getmask("₹")) != bytes(font.getmask("\uffff")):
                return name
    raise SystemExit("No font with a rupee sign was found on this computer.")


def one_digital_bill_per_supplier() -> list[MadeUpBill]:
    """Free to read. Only the question what a bill is for can cost a paisa or two."""
    found: dict[str, MadeUpBill] = {}
    for one in thousand_bills():
        if one.kind == "digital":
            found.setdefault(one.supplier.name, one)
    return list(found.values())


def _shuffled_scans() -> list[MadeUpBill]:
    scans = [one for one in thousand_bills() if one.is_scan and one.kind == "scan"]
    random.Random(7).shuffle(scans)  # noqa: S311 - made-up test data, not a secret
    return scans


def _drawn(one: MadeUpBill, number: int, font_file: str) -> bytes:
    sheet = DESIGNS[one.design](one.paper)
    return as_photo(sheet, font_file=font_file, seed=number, blur=BLUR[number % len(BLUR)])


def photos(count: int) -> list[MadeUpBill]:
    """Bills from the 1,000 that came in as photos, now drawn as real, blurred pictures."""
    font_file = font_with_rupee_sign()
    return [
        replace(one, name=f"photo_{number:03}.jpg", data=_drawn(one, number, font_file))
        for number, one in enumerate(_shuffled_scans()[:count])
    ]


def the_whole_thousand() -> list[MadeUpBill]:
    """All 1,000 files, with a real picture for every photo."""
    font_file = font_with_rupee_sign()
    bills = thousand_bills()
    scans = _shuffled_scans()
    scans += [one for one in bills if one.is_scan and one.kind != "scan" and not one.twin_of]
    pictures = {one.name: _drawn(one, n, font_file) for n, one in enumerate(scans)}
    for number, one in enumerate(one for one in bills if one.is_scan and one.twin_of):
        is_copy = one.kind == "the same file twice"
        pictures[one.name] = (
            pictures[one.twin_of] if is_copy else _drawn(one, len(scans) + number, font_file)
        )
    return [replace(one, data=pictures.get(one.name, one.data)) for one in bills]


@contextmanager
def kept_readings(folder: Path) -> Iterator[list[Decimal]]:
    """Write down every paid answer. The same picture again uses the answer on file, for nothing.

    Gives the price of every reading that was used, also of those from the file.
    """
    prices: list[Decimal] = []
    real = AIGateway.read_bill_file
    path = folder / "readings.jsonl"
    known = {
        (row["sha256"], row["mode"]): row
        for row in map(json.loads, path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
    }

    def read(self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str) -> Any:
        sha256 = hashlib.sha256(file_bytes).hexdigest()
        row = known.get((sha256, mode))
        if row is not None:
            prices.append(Decimal(row["cost_inr"]))
            quality = Decimal(row["quality"]) if row["quality"] != "None" else None
            reading = BillReading(fields=row["fields"], text=row["text"], pages=1, quality=quality)
            return reading, Decimal(row["cost_inr"])
        answer = real(self, file_bytes, mode=mode, filename=filename, mime_type=mime_type)
        if answer is not None:
            reading, cost = answer
            prices.append(cost)
            row = {
                "file": filename, "sha256": sha256, "mode": mode, "cost_inr": str(cost), "fields": reading.fields,
                "quality": str(reading.quality), "text": reading.text,
            }  # fmt: skip
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return answer

    with patch.object(AIGateway, "read_bill_file", read):
        yield prices


def paid_so_far(folder: Path) -> Decimal:
    paths = (folder / "cost.jsonl", folder / "decisions.jsonl")
    return sum((guard.row_cost(row) for path in paths for row in guard.read_rows(path)), Decimal(0))


def live_gateway(folder: Path) -> AIGateway:
    gateway = AIGateway(
        ledger_path=folder / "cost.jsonl",
        decisions_ledger_path=folder / "decisions.jsonl",
        decisions_cache_dir=folder / "decisions_cache",
    )
    if gateway.offline_mode:
        raise SystemExit("AI is off, or no key is saved on this computer.")
    return gateway


def run(bills: Sequence[MadeUpBill], folder: Path) -> tuple[list[Graded], Decimal, float]:
    before = paid_so_far(folder)
    gateway = live_gateway(folder)
    with (
        today_is(TODAY),
        same_dollar_rate(),
        kept_readings(folder),
        empty_lemon(gateway) as (store, client, _),
    ):
        start = time.perf_counter()
        files = add_folder(client, {one.name: one.data for one in bills})
        seconds = time.perf_counter() - start
        state = store.get_workspace_state()
    saved = {one.bill_id: one for one in (*state.verified_bills, *state.pending_bills)}
    return grade(bills, files, saved), paid_so_far(folder) - before, seconds


def main() -> int:
    parser = argparse.ArgumentParser(description="Read blurred made-up bills with the real reader.")
    parser.add_argument("--photos", type=int, default=10)
    parser.add_argument("--skip", type=int, default=0, help="photos already read in an earlier run")
    parser.add_argument("--spend", type=Decimal, required=True, help="hard stop in rupees")
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--digital", action="store_true", help="digital bills, one per supplier")
    parser.add_argument("--everything", action="store_true", help="all 1,000 files")
    parser.add_argument("--draw-only", action="store_true", help="save the pictures, pay nothing")
    args = parser.parse_args()
    folder: Path = args.folder.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        LEMON_DATA_DIR=str(folder / "data"),
        LEMON_DB_PATH=str(folder / "data" / "lemon.db"),
        LEMON_DECISIONS_LEDGER=str(folder / "decisions.jsonl"),
        LEMON_AI_MONTHLY_BUDGET_INR=str(args.spend),
    )
    if args.everything:
        before = paid_so_far(folder)
        with kept_readings(folder) as prices:
            found = thousand_bills_suite.run(bills=the_whole_thousand(), live=live_gateway(folder))
        thousand_bills_suite.show(found, examples=100)
        print(f"{len(prices)} readings, worth Rs {sum(prices)} when nothing was read before")
        print(f"paid Rs {paid_so_far(folder) - before} now, Rs {paid_so_far(folder)} in all")
        return 1 if found["mistakes"] else 0
    bills = (
        one_digital_bill_per_supplier()
        if args.digital
        else photos(args.skip + args.photos)[args.skip :]
    )
    for one in bills:
        (folder / one.name).write_bytes(one.data)
    if args.draw_only:
        print(f"{len(bills)} pictures in {folder}")
        return 0
    graded, cost, seconds = run(bills, folder)
    for one in graded:
        name = one.bill.name
        sharpness = "" if args.digital else f"blur {BLUR[int(name[6:9]) % len(BLUR)]}"
        print(f"{name} {sharpness} {one.bill.design:10} wanted {one.bill.expect:5} "
              f"did {one.did:5} {one.wrong or ('' if one.did == one.bill.expect else one.said)}")
    print(Counter(one.did for one in graded), f"wrong: {sum(bool(one.wrong) for one in graded)}")
    print(f"paid Rs {cost} for {len(bills)} photos in {seconds:.0f} seconds")
    return 1 if any(one.wrong for one in graded) else 0


if __name__ == "__main__":
    raise SystemExit(main())
