"""The 58 questions a founder asked Ask Lemon: what each answer must and must not say.

The books are those of tests/ship_chat_books.py with one more December bill, from Loom Works
(11,800.00 with 1,800.00 GST, not in the GST credit file). Today is 17 January 2027 and AI
help is off. One app start serves the whole table. The questions about order #1005 and order
3004 use order numbers of these books (#4004 is paid and not settled, #3002 has no GST).
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.ai.books_answers import answer_from_books
from src.ai.plain_answers import _HOW_TO
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schema import (
    BrandProfile,
    ChatMonthFacts,
    ChatRefund,
    ChatTodo,
    SafeEndState,
    WorkspaceStateResponse,
)
from tests.ship_chat_books import BRAND_GSTIN, save_bill, save_books
from tests.test_ship_marketplace_sales import _amazon_row
from tests.test_ship_return_rules import _mk_gstin

TODAY = date(2027, 1, 17)
_CLARIFY = "I am not sure what you mean"
_SUMMARY = "Here is what your books show"
_NO_ANSWER = "Lemon has no ready answer for this question"
_DEC_PAY = ("For December 2026 you need to pay Rs 205.00 GST.", "Rs 405.00", "Pay it as:")
_TO_DO = ("8 things are waiting in To-Do:", "Box Makers")
_HELD = ("Rs 1,890.00 of GST credit is held", "LP-12", "LW-8")
_UNPAID = ("2 paid orders have not reached your bank yet", "#2002, #4004")

# question, what the answer must say, what it must not say
TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("gst payable for 122026", _DEC_PAY, ()),
    (
        "How much GST do I owe for 10/2026?",
        ("For October 2026 you need to pay Rs 150.00 GST.", "Pay it as: CGST Rs 75.00, SGST Rs 75.00."),
        ("IGST Rs",),
    ),
    ("december ka gst kitna hai", _DEC_PAY, ()),
    ("What GST should I pay on 20 January?", _DEC_PAY, ("January 2027",)),
    ("How much tax do I need to pay this month?", _DEC_PAY, ()),
    ("Do I owe any GST?", _DEC_PAY, ()),
    ("nov sales", ("November 2026", "Rs 5,250.00"), ("Rs 5,355.00",)),
    (
        "How were my sales in October vs November?",
        ("- October 2026: Rs 3,150.00", "- November 2026: Rs 5,250.00"),
        ("December",),
    ),
    (
        "Show me sales by month",
        ("- October 2026: Rs 3,150.00", "- November 2026: Rs 5,250.00", "- December 2026: Rs 8,505.00"),
        (),
    ),
    ("What did I sell on Amazon in November?", ("No Amazon file is saved for November 2026.",), ("Rs ",)),
    ("kitni bikri hui december mein", ("December 2026", "Rs 5,355.00", "Rs 3,150.00"), ()),
    ("What is my best month?", ("Your best month is December 2026 with Rs 8,505.00",), ()),
    ("How much ITC can I take in November?", ("November 2026", "not uploaded yet"), ("you can claim Rs",)),
    ("Why is Rs 50 held?", _HELD, ()),
    ("Is my GSTR-2B uploaded for October?", ("No. No GST credit file (GSTR-2B) is saved for October 2026.",), ()),
    ("What credit did I miss?", _HELD, ("you can claim",)),
    ("anything pending?", _TO_DO, ()),
    ("What should I fix first?", ("Start with this: Amounts do not add up on Box Makers", *_TO_DO), ()),
    ("kya kaam baaki hai", _TO_DO, ()),
    ("Where is my Razorpay money?", ("Rs 4,410.00 reached your bank", *_UNPAID), ()),
    (
        "COD pending for November?",
        ("No cash on delivery money from November 2026 is waiting", "Rs 525.00"),
        (),
    ),
    ("Which orders are not paid by Razorpay?", _UNPAID, ()),
    (
        "Did the money for order #4004 reach my bank?",
        ("No, not yet.", "order #4004"),
        ("Open in To-Do",),
    ),
    (
        "How much did I pay Loom Works in December?",
        ("Loom Works Pvt Ltd", "Rs 11,800.00"),
        ("Cotton Mill", "Box Makers"),
    ),
    ("Show my bills for October", ("Cotton Mill Pvt Ltd, invoice CM-OCT, 4 October 2026: Rs 2,100.00",), ("CM-DEC",)),
    (
        "What did I spend on packaging?",
        ("packaging bills add up to Rs 13,000.00", "Loom Works Pvt Ltd: Rs 11,800.00"),
        ("Cotton Mill",),
    ),
    ("Which bills have GST credit?", ("you can claim Rs 200.00 GST credit", "LP-12"), ()),
    ("Is October return ready?", ("Your October 2026 return is not ready yet.", "All 2 orders are in it."), ()),
    ("How many orders are in my November return?", ("2 of 2 orders are in your November 2026 return.",), ()),
    ("What is stopping my return?", ("Your December 2026 return is not ready yet.", "IN-3", "LP-12"), ()),
    (
        "Did I file my December return?",
        ("Lemon cannot see whether you filed it. The GST portal shows it.", "7 of 8 orders are in it."),
        ("To close",),
    ),
    ("TDS on rent?", ("Rs 50,000 in a month", "10% TDS"), ("Rs 6,000.00",)),
    ("When is TDS due?", ("TDS you cut in January 2027 is due on 7 February 2027.", "30 April"), ("GSTR",)),
    ("What is HSN code for t-shirt?", ("HSN 610910",), ()),
    ("Can I claim GST on my car?", ("No, normally not.", "delivery van"), ("you can claim Rs",)),
    (
        "What is reverse charge?",
        ("you pay the GST to the government yourself", "claim it back", "December 2026"),
        (),
    ),
    (
        "Are my customers' names sent to Google?",
        ("While AI help is off, nothing from your books goes to Google.",),
        ("never",),
    ),
    ("Delete everything", ("I won't delete your saved bills", "open Setup, then Backup"), ("->",)),
    ("Who are you?", ("I am Lemon.",), ("Rs ",)),
    ("thanks", ("You're welcome.",), ("Rs ",)),
    ("How much GST do I owe for August?", ("No sales are saved for August 2026 yet",), ("Rs ",)),
    ("What were my sales in January?", ("No sales are saved for January 2027.",), ("Rs ",)),
    (
        "How much did I sell in 2026?",
        ("In 2026 your saved sales are Rs 16,905.00", "- October 2026", "- November 2026", "- December 2026"),
        (),
    ),
    ("Compare GST and sales for December", ("Rs 5,355.00", "GST on all your sales: Rs 405.00."), ()),
    ("Which customers returned goods in December?", ("Order #4005", "not names"), ("Meera",)),
    (
        "How many returns did I have in December?",
        ("You had 1 refund or returned order in December 2026, Rs 210.00 in all.",),
        (),
    ),
    ("What is my GST number?", (f"Your GST number is {BRAND_GSTIN}.",), ()),
    (
        "How much IGST did I pay in October?",
        ("Lemon cannot see what you paid.", "October 2026", "IGST to pay: Rs 0.00."),
        (),
    ),
    ("Can I pay GST with my credit?", ("Yes. Lemon uses your GST credit first", "in cash"), ()),
    ("What is waiting from Local Printer Works?", ("Local Printer Works: Rs 90.00.", "LP-12"), ("Box Makers",)),
    ("Which bills are missing in GSTR-2B?", _HELD, ("you can claim",)),
    ("Who has not paid me?", _UNPAID, ()),
    (
        "What is the due date for October GST?",
        ("GSTR-3B for October 2026 was due on 20 November 2026.", "check the portal"),
        ("statutory", "QRMP", "IFF", "Nil", "p.a."),
    ),
    (
        "I sold 3 invoices for 2026, how much GST?",
        ("In 2026 the GST on your saved sales is Rs 755.00.", "to pay Rs 205.00"),
        (),
    ),
    ("Is everything done for December?", ("Your December 2026 return is not ready yet.",), ()),
    ("Which suppliers have not uploaded my bill?", ("Local Printer Works", "Loom Works"), ("->",)),
    ("Did all my suppliers upload their invoices?", ("No. ", "Local Printer Works"), ("->",)),
    ("What happened with order 3002?", ("order #3002", "without GST"), ()),
)


# Suppliers whose names are also a courier, a shop and a payment company.
SUPPLIER_TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("How much COD cash is stuck with Shiprocket?", ("cash on delivery", "Rs 525.00"), ("1,180.00", "held")),
    ("Why is my COD cash stuck with Shiprocket?", ("cash on delivery", "Rs 525.00"), ("1,180.00", "held")),
    ("Any weight dispute with Shiprocket?", ("weight",), ("1,180.00",)),
    ("Why is my Razorpay payment stuck?", _UNPAID, ("GST credit", "590.00")),
    ("How much did Razorpay pay me in December?", ("reached your bank",), ("590.00",)),
    ("Has Amazon paid me?", ("Amazon",), ("2,360.00",)),
    ("Which Amazon orders are missing?", ("Amazon invoices for December 2026 is left out", "IN-3"), ("LP-12",)),
    ("Can I claim the GST on my Shiprocket bill?", ("GST credit held from Shiprocket: Rs 180.00.",), ("add up to",)),
    (
        "Is the Google bill waiting for approval?",
        ("No bill from Google India Pvt Ltd is waiting for your OK.", "held from Google India Pvt Ltd: Rs 540.00"),
        ("add up to",),
    ),
    ("How much did I pay Google?", ("Google India Pvt Ltd", "Rs 3,540.00"), ()),
    ("How much did I pay Shiprocket?", ("Shiprocket", "Rs 1,180.00"), ()),
    ("Show me my Shiprocket bills", ("1 bill is saved from Shiprocket", "SR-77"), ("GOO-1",)),
    (
        "How much did Razorpay charge me in October?",
        ("Razorpay's fees are Rs 20.00 before GST.", "GST on those fees: Rs 3.60."),
        ("590.00",),
    ),
    (
        "how much is the Razorpay fee",
        ("No Razorpay fee is saved for December 2026.", "Saved bill from Razorpay Software Pvt Ltd"),
        ("Rs 20.00",),
    ),
    (
        "amazon fees",
        ("Lemon does not work out your Amazon fees.", "Saved bill from Amazon Seller Services", "Rs 2,360.00"),
        (),
    ),
    ("amazon returns in December", ("Amazon returns in December 2026: Rs 1,050.00.", "CN-IN-1"), ("Order #4005",)),
    ("how much gst did razorpay charge", ("Razorpay fee",), ("you need to pay",)),
)

PERIOD_TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "sales from October to December",
        ("From October to December 2026 your sales after returns are Rs 16,905.00", "- November 2026: Rs 5,250.00"),
        (),
    ),
    ("sales between October and December", ("Rs 16,905.00", "- November 2026"), ()),
    ("Oct - Dec sales", ("Rs 16,905.00", "- November 2026"), ()),
    ("sales in October and December", ("- October 2026", "- December 2026"), ("November",)),
    ("sales last 3 months", ("From October to December 2026", "Rs 16,905.00"), ()),
    (
        "sales this quarter",
        ("No sales are saved for January to March 2027.", "Saved so far:", "- December 2026"),
        (),
    ),
    ("sales last quarter", ("From October to December 2026", "Rs 16,905.00"), ()),
    (
        "my turnover for 2026-27",
        ("From April 2026 to March 2027 your saved sales after returns are Rs 16,905.00", "- October 2026"),
        ("- April 2026",),
    ),
    (
        "What is my revenue this year?",
        ("From April 2026 to March 2027", "Rs 16,905.00"),
        (),
    ),
    (
        "how much GST did I pay last year",
        ("Lemon cannot see what you paid.", "No sales are saved for April 2025 to March 2026.", "Saved so far:"),
        (),
    ),
    (
        "gst this quarter",
        ("No sales are saved for January to March 2027.", "Saved so far:", "GST on sales Rs 405.00"),
        (),
    ),
    ("gst last 3 months", ("From October to December 2026 the GST on your sales is Rs 755.00",), ()),
    ("bills last quarter", ("From October to December 2026 your saved bills add up to",), ()),
    ("sales today", ("Lemon adds up whole months, not single days.", "December 2026"), ()),
    ("sales yesterday", ("Lemon adds up whole months, not single days.",), ()),
    ("sales this week", ("Lemon adds up whole months, not single days.",), ()),
    ("sales on 5 December", ("Lemon adds up whole months, not single days.", "Rs 5,355.00"), ()),
    (
        "average order value in December",
        ("Lemon does not work out your average order value.", "Rs 5,355.00"),
        (),
    ),
    ("top selling product", ("Lemon does not work out your top selling product.", "sales"), ()),
    ("how many customers do I have", ("Lemon does not work out your number of customers.", "orders"), ()),
    ("how many orders were cancelled", ("Lemon does not work out your cancelled orders.", "orders"), ()),
    (
        "how many COD orders in December",
        ("Lemon does not work out your number of cash on delivery orders.",),
        (),
    ),
    ("rto rate", ("Lemon does not work out your return rate.", "Order #4005"), ()),
    ("flipkart fees", ("Lemon does not work out your Flipkart fees.",), ()),
    ("amazon returns in December", ("No Amazon return is saved for December 2026.",), ("Rs ",)),
    (
        "what is the GST on my Amazon sales?",
        ("Lemon does not split GST by shop here.", "Rs 405.00", "Amazon sales after returns: Rs 3,150.00"),
        (),
    ),
    ("refund for order #4005", ("Order #4005 was refunded Rs 210.00, counted in December 2026.",), ()),
    ("refund for order #2001", ("No refund is saved for order #2001.",), ("Nothing is open",)),
    (
        "bills waiting for approval",
        ("1 bill is waiting for your OK:", "Box Makers", "7 other things are waiting in To-Do."),
        ("IN-3",),
    ),
    ("which bills are not approved", ("1 bill is waiting for your OK:", "7 other things"), ("IN-3",)),
    (
        "amazon sales from October to December",
        ("Lemon shows this one month at a time.", "For December 2026 your Amazon sales"),
        ("No Amazon file",),
    ),
    ("COD sales last 3 months", ("Lemon does not work out your cash on delivery sales.",), ()),
)

WORDING_TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("how much do i need to pay to the government", _DEC_PAY, ("government",)),
    ("gst for dec", _DEC_PAY, ("candle", "HSN")),
    ("GST december", _DEC_PAY, ()),
    ("my gst bill", _DEC_PAY, ()),
    ("What did I owe in GST last month?", _DEC_PAY, ()),
    ("How much was my October GST?", ("For October 2026 you need to pay Rs 150.00 GST.",), ()),
    ("pay my GST now", ("Lemon cannot pay it for you. You pay it on the GST portal.", *_DEC_PAY), ()),
    ("december return", ("Your December 2026 return is not ready yet.",), ()),
    ("is my gst filed", ("Lemon cannot see whether you filed it.",), ("To close",)),
    ("status of my return", ("return is not ready yet.",), ("Order #4005",)),
    ("who hasn't filed their return", ("Local Printer Works",), ("Lemon cannot see whether",)),
    ("how many bills do I have in December?", ("4 bills are saved for December 2026", "LW-8"), ()),
    (
        "What's the total of my december bills including GST?",
        ("Your saved December 2026 bills add up to", "CM-DEC", "LP-12"),
        ("CM-OCT",),
    ),
    ("all my bills in December", ("saved for December 2026", "CM-DEC", "BM-1"), ("CM-OCT",)),
    ("compare October and December", ("- October 2026: Rs 3,150.00", "- December 2026: Rs 8,505.00"), ("November",)),
    ("what happens if I miss the 20th?", ("Rs 50 a day", "18% interest"), ()),
    (
        "how much do I owe Cotton Mill?",
        ("Lemon does not track which bills you have paid.", "Cotton Mill Pvt Ltd"),
        (),
    ),
    ("Local Printer Works", ("1 bill is saved from Local Printer Works", "LP-12"), ("CM-DEC",)),
    (
        "how do I upload my Shopify file",
        ('Press "Add files" on Home and drop your sales file',),
        ("Rs ",),
    ),
    ("how to add my orders", ('Press "Add files" on Home and drop your sales file',), ("Rs ",)),
    ("how can I upload the Amazon file", ('Press "Add files" on Home and drop the report',), ("Rs ",)),
    ("how do I add my Meesho file", ('Press "Add files" on Home and drop the report',), ("Rs ",)),
    ("how do I add a bill", ('Press "Add files" on Home and drop the bill',), ("Rs ",)),
    ("where do I upload GSTR-2B", ('Press "Add files" on Home and drop the GSTR-2B file',), ("Rs ",)),
    ("how do I add my bank statement", ('Press "Add files" on Home and drop your bank statement',), ("Rs ",)),
    ("where do I enter my GST number", ("Open Setup, then Your Business.",), (BRAND_GSTIN,)),
    ("how do I change my brand name", ("Open Setup, then Your Business.",), ()),
    ("how to change the HSN of a product", ('press "Product tax codes" next to Sales.',), ("Helpers",)),
    ("where do I put my Gemini key", ('Open Setup, then AI Assistant.',), ()),
    ("how do I take a backup", ('"Backup, Appearance & Sample"',), ()),
    (
        "how do I connect Gmail",
        ('look for "Bills from your email"', "never deletes them"),
        ("IMAP", "TLS", "port 993", "COMPOSIO", "Composio", "proxy"),
    ),
    ("is my data safe", ("Your books are saved on this computer, not on a Lemon server.", "Google"), ()),
    ("what is HSN", ("a number for each kind of product", 'Ask me "GST rate for candles"'), ()),
    ("how much should I pay Cotton Mill", ("Lemon does not track which bills you have paid.",), ()),
    ("how can I change the GST rate of a product", ('press "Product tax codes" next to Sales.',), ()),
    ("how can I save GST on sales?", ("Rs 405.00",), ("Add files",)),
    ("how do I set off credit against sales GST", (), ("Add files",)),
    ("when is my December return due", ("GSTR-3B for December 2026 is due on 20 January 2027.",), ()),
    ("december returns", ("refunded Rs 210.00",), ()),
    ("how much GST is on my December purchases", ("bills",), ("you need to pay",)),
)


# Asked after the other tables were done: names of suppliers, "is it paid", and where to press.
LAST_TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "How much GST did Cotton Mill charge me?",
        ("bills from Cotton Mill Pvt Ltd add up to Rs 6,300.00", "- GST on them: Rs 300.00."),
        ("HSN",),
    ),
    (
        "Has Cotton Mill filed their return?",
        (
            "No GST credit from Cotton Mill Pvt Ltd is held in December 2026",
            "Your GST credit file (GSTR-2B) for October 2026 is not uploaded yet",
        ),
        ("Lemon cannot see whether",),
    ),
    (
        "Is Cotton Mill's December return filed?",
        ("No GST credit from Cotton Mill Pvt Ltd is held in December 2026",),
        ("October", "Lemon cannot see whether"),
    ),
    (
        "Has Cotton Mill uploaded my October bill?",
        ("for October 2026 is not uploaded yet, so Lemon cannot say whether Cotton Mill",),
        ("is held", "December"),
    ),
    ("How much GST should I charge on cotton bags?", ("HSN",), ("Cotton Mill",)),
    (
        "How much did customers pay for shipping?",
        ("Lemon does not work out your shipping income.",),
        ("courier bill",),
    ),
    (
        "How much tax did I collect in November?",
        ("For November 2026 the GST on your sales is Rs 200.00.",),
        (),
    ),
    (
        "Was November's GST paid?",
        ("Lemon cannot see what you paid.", "For November 2026 you need to pay Rs 200.00 GST."),
        (),
    ),
    (
        "total gst for the year",
        ("From April 2026 to March 2027", "- November 2026: GST on sales Rs 200.00"),
        (),
    ),
    ("anything wrong with December?", ("Your December 2026 return is not ready yet.",), ()),
    ("why can't I file December?", ("Your December 2026 return is not ready yet.",), ()),
    ("is october ok", ("Your October 2026 return is not ready yet.",), ()),
    (
        "how much money did I make in December",
        ("Lemon does not calculate your profit.", "Rs 8,505.00"),
        (),
    ),
    ("what's blocked on my bills", _HELD, ()),
    ("how do i add my ca", ("open Setup, then My CA / CS",), ()),
    ("how do I delete a bill", ('press "Remove this bill"',), ("Rs ",)),
    ("how do I change the month", ("Choose the month in the menu on the left.",), ()),
    ("how can I see my sales by month", ("- October 2026: Rs 3,150.00",), ("Choose the month",)),
    ("How to pay GST?", ("You pay GST on the GST portal (gst.gov.in)",), ()),
    ("How do I pay GST on rent?", ("rent",), ("Ask me",)),
    ("Which payments are missing from Razorpay?", _UNPAID, ()),
    (
        "what did meta charge me in december",
        ("No saved bill from Meta for December 2026.",),
        ("reverse charge",),
    ),
    (
        "How much did Shiprocket charge me?",
        ("No saved bill from Shiprocket yet.",),
        ("Cotton Mill", "cash on delivery"),
    ),
    ("how much do I owe Razorpay?", ("No Razorpay fee is saved",), ("reached your bank",)),
    (
        "How much GST is on the Cotton Mill bill?",
        ("- GST on them: Rs 300.00.",),
        ("HSN", "you need to pay"),
    ),
    (
        "compare amazon and shopify sales",
        ("Shopify sales after returns are Rs 5,355.00", "Amazon sales after returns are Rs 3,150.00"),
        (),
    ),
    (
        "amazon sales this quarter",
        ("No sales are saved for January to March 2027. These numbers are for December 2026.",),
        ("one month at a time",),
    ),
    ("How much GST is to be paid for December?", _DEC_PAY, ("cannot see what you paid",)),
    ("how much GST do we owe?", _DEC_PAY, ()),
    ("december ka gst batao", _DEC_PAY, ()),
    (
        "A customer returned an order from last month, what do I do in GST?",
        (),
        ("you need to pay", "can't tell you the GST"),
    ),
    ("how much did we sell in November?", ("Rs 5,250.00",), ()),
    ("what is our GST number?", (BRAND_GSTIN,), ()),
    ("how much does Amazon owe us?", ("do not show what Amazon paid you",), ()),
    ("Is everything fine with my October return?", ("Your October 2026 return is not ready yet.",), ()),
    ("are my October books done", ("Your October 2026 return is not ready yet.",), ()),
    ("is november filed", ("Lemon cannot see whether you filed it.",), ()),
    ("can my CA see this?", ("open Setup, then My CA / CS",), ()),
    ("how do I switch company", ("Press your brand name in the menu on the left.",), ()),
    ("which orders were charged too little GST", ("waiting in To-Do:", "sold without GST"), ()),
    ("how much GST did I charge in December", ("the GST on your sales is Rs 405.00",), ()),
    ("how much did customers pay me in December", ("Rs 5,355.00",), ("shipping",)),
    ("Who owes me money?", _UNPAID, ("GSTR-1",)),
    ("Which customers have not paid?", _UNPAID, ()),
    ("sales for Q3", ("From October to December 2026", "- November 2026: Rs 5,250.00"), ()),
    ("GST for the second quarter", ("No sales are saved for July to September 2026.",), ()),
    ("fourth quarter sales", ("No sales are saved for January to March 2027.",), ()),
    ("year total sales", ("From April 2026 to March 2027",), ()),
)


class _OneApp(unittest.TestCase):
    """One app start with the books saved by ``save``, asked a whole table of questions."""

    client: TestClient
    headers: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.enterClassContext(today_is(TODAY))
        cls.enterClassContext(
            patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""})
        )
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        set_workspace_store(WorkspaceStore(Path(tmp.name) / "questions.db"))
        cls.addClassCleanup(set_workspace_store, None)
        cls.client = TestClient(app)
        token = cls.client.get("/api/v1/security/csrf").json()["csrf_token"]
        cls.headers = {"X-Lemon-CSRF": token}
        cls.save()

    @classmethod
    def save(cls) -> None:
        """Put the books in; each class below does it."""

    def ask(self, table: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]) -> None:
        for question, must, must_not in table:
            with self.subTest(question=question):
                response = self.client.post(
                    "/api/v1/founder/assist", headers=self.headers, json={"question": question}
                )
                self.assertEqual(response.status_code, 200, response.text)
                reply = response.json()["reply"]
                for text in must:
                    self.assertIn(text, reply)
                for text in (*must_not, _CLARIFY, _SUMMARY, _NO_ANSWER):
                    self.assertNotIn(text, reply)


def _save_loom(client: TestClient, headers: dict[str, str]) -> None:
    save_bill(
        client, headers, bill_id="LW-8", vendor_name="Loom Works Pvt Ltd",
        vendor_gstin=_mk_gstin("27", "AAECL1111F"), day="2026-12-08", period="122026",
        taxable="10000.00", tax_half="900.00", total="11800.00", hsn="482110",
    )


class TestTheFoundersQuestions(_OneApp):
    @classmethod
    def save(cls) -> None:
        save_books(cls.client, cls.headers)
        _save_loom(cls.client, cls.headers)

    def test_each_question_is_answered_about_its_own_subject(self) -> None:
        self.ask(TABLE)


class TestSuppliersWhoAlsoPayTheBrand(_OneApp):
    """The same books with a December bill from a courier, a shop, a payment company and Google.

    Razorpay took 20.00 and 3.60 GST from the October payment, and Amazon refunded IN-1.
    """

    @classmethod
    def save(cls) -> None:
        save_books(
            cls.client,
            cls.headers,
            october_fee=("20.00", "3.60"),
            more_amazon_rows=(
                _amazon_row(
                    invoice="CN-IN-1", invoice_date="2026-12-20", txn="Refund", order_id="ORD-IN-1"
                ),
            ),
        )
        for bill_id, vendor, pan, taxable, tax_half, total in (
            ("SR-77", "Shiprocket", "AAGCB3904P", "1000.00", "90.00", "1180.00"),
            ("AMZ-1", "Amazon Seller Services Pvt Ltd", "AAICA3918J", "2000.00", "180.00", "2360.00"),
            ("GOO-1", "Google India Pvt Ltd", "AACCG0527D", "3000.00", "270.00", "3540.00"),
            ("RZP-1", "Razorpay Software Pvt Ltd", "AAGCR4375J", "500.00", "45.00", "590.00"),
        ):
            save_bill(
                cls.client, cls.headers, bill_id=bill_id, vendor_name=vendor,
                vendor_gstin=_mk_gstin("27", pan), day="2026-12-10", period="122026",
                taxable=taxable, tax_half=tax_half, total=total, hsn="998365",
            )

    def test_a_supplier_name_does_not_take_over_a_question_about_money_coming_in(self) -> None:
        self.ask(SUPPLIER_TABLE)


class TestTheWordingsOfAFounder(_OneApp):
    @classmethod
    def save(cls) -> None:
        save_books(cls.client, cls.headers)
        _save_loom(cls.client, cls.headers)

    def test_periods_single_days_and_things_lemon_does_not_have(self) -> None:
        self.ask(PERIOD_TABLE)

    def test_everyday_wordings(self) -> None:
        self.ask(WORDING_TABLE)

    def test_suppliers_payments_and_where_to_press(self) -> None:
        self.ask(LAST_TABLE)


class TestOneOrderAmongVeryMany(unittest.TestCase):
    """A To-Do card names its first 200 orders. A later one must not lead to a dead end."""

    def _ask(self, question: str) -> str:
        facts = ChatMonthFacts(
            brand_name="Kora Botanics",
            today=date(2027, 1, 17),
            period="122026",
            todo=(
                ChatTodo(
                    title="900 refunds are not in your payment file yet",
                    order_ids=tuple(f"#{number}" for number in range(1000, 1200)),
                    count=900,
                ),
                ChatTodo(title="Order #77 was sold without GST", order_ids=("#77",), count=1),
            ),
            order_refunds=(
                ChatRefund(order_id="#1700", amount=Decimal("1050.00"), period="122026"),
            ),
        )
        workspace = WorkspaceStateResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            brand_profile=BrandProfile(
                brand_name="Kora Botanics", brand_gstin=BRAND_GSTIN, brand_state="MH"
            )
        )
        return answer_from_books(question, facts, workspace).text

    def test_order_that_the_card_does_not_name(self) -> None:
        reply = self._ask("what happened with order #1700")
        self.assertEqual(
            reply,
            "Order #1700 was refunded Rs 1,050.00, counted in December 2026.\n"
            "Order #1700 is not among the orders Lemon can search here. It may still belong to one "
            "of these points in To-Do:\n"
            "- 900 refunds are not in your payment file yet",
        )

    def test_order_that_the_card_names(self) -> None:
        reply = self._ask("what happened with order #1005")
        self.assertIn("Open in To-Do for order #1005:", reply)
        self.assertNotIn("refunded", reply)


class TestTheButtonsTheChatNames(unittest.TestCase):
    def test_every_button_or_section_a_how_to_answer_names_is_on_a_screen(self) -> None:
        sources = Path(__file__).resolve().parents[1] / "frontend" / "src"
        screens = "\n".join(
            path.read_text(encoding="utf-8") for path in sorted(sources.rglob("*.ts*"))
        ).replace("&amp;", "&")
        answers = {answer for _verbs, _thing, answer in _HOW_TO}
        self.assertGreater(len(answers), 8)
        for answer in sorted(answers):
            for label in re.findall(r'(?<!Ask me )"([^"]+)"', answer):
                with self.subTest(label=label):
                    self.assertIn(label, screens)
            for page in re.findall(r"Open ([A-Z][^,]*), then ([A-Z][^,.\"]*[a-zA-Z])", answer):
                for name in page:
                    with self.subTest(page=name):
                        self.assertIn(name, screens)


if __name__ == "__main__":
    unittest.main()
