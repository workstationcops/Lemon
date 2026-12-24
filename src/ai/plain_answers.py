"""Answers that need no books: small talk, and filing dates the API has worked out."""

from __future__ import annotations

import re
from datetime import date

from src.ai.answer_parts import day_label, month_label
from src.ai.question_topics import as_one_person, asks_late_fee, due_forms
from src.schema import ChatDueDate

WHO_I_AM = (
    "I am Lemon. I answer questions about your GST, sales, bills, GST credit, payouts and "
    "To-Do list from what is saved here."
)
EVERY_THREE_MONTHS = (
    "If you file every three months: GSTR-1 is due on the 13th and GSTR-3B on the 22nd or "
    "24th after the quarter ends, and you pay GST by the 25th in the first two months."
)
_DATE_MAY_MOVE = "The government sometimes moves a date, so check the portal."
_LATE_FEE = "late costs Rs 50 a day (Rs 20 a day if you had no sales)"
_FORM_NAMES = {"gstr1": "GSTR-1", "gstr3b": "GSTR-3B", "gstr2b": "GSTR-2B"}

_THANKS_RE = re.compile(
    r"^(?:ok(?:ay)?[\s,]+)?(?:thanks?(?:\s+you)?(?:\s+so\s+much|\s+a\s+lot)?|thank\s+u|thx|"
    r"shukriya|dhanyava+d)[\s!.]*$"
)
_HELLO_RE = re.compile(
    r"^(?:(?:hi+|hello|hey|namaste|good\s+(?:morning|afternoon|evening))(?:\s+lemon)?[\s!.,]*)?"
    r"(?:(?:who|what)\s+are\s+you|what\s+can\s+(?:you\s+do|i\s+ask(?:\s+you)?))?[\s?!.]*$"
)
_PRIVACY_RE = re.compile(
    r"(?=.*\b(?:google|gemini)\b)(?=.*\b(?:send\w*|sent|shar\w+)\b)"
    r"(?=.*\b(?:data|names?|books|info\w*|details|anything|customers?)\b)"
)


_DATA_SAFE_RE = re.compile(
    r"\b(?:is|are)\s+(?:my|our)\s+(?:data|books|details|info\w*)\s+(?:safe|secure|private)\b|"
    r"\bwhere\s+(?:is|are)\s+(?:my|our)\s+(?:data|books)\s+(?:saved|stored|kept)\b"
)
_HOW_RE = re.compile(
    r"^(?:(?:so|and|ok|okay)\s+)?(?:how\s+(?:do|can|should)\s+(?:i|we)|how\s+to|"
    r"where\s+(?:do|can|should)\s+(?:i|we))\b"
)
# Words for putting a file into Lemon, and for changing something it holds.
_PUT_IN = r"\b(?:upload|add|import|enter|attach|drop|put|load)\b"
_CHANGE = r"\b(?:add|enter|change|update|edit|set(?!\s*off)|correct|put|switch\s+on|turn\s+on|enable|connect)\b"
_UPLOAD_SALES = (
    'Open Money & Tax, then Monthly Filing, and press "Upload sales or bills". If that button is '
    'not there, press "Add bill or file" in Money & Tax.'
)
# (the verbs, the thing, the answer). The first thing named wins, so the exact ones come first.
_HOW_TO: tuple[tuple[re.Pattern[str], re.Pattern[str], str], ...] = tuple(
    (re.compile(verbs), re.compile(thing), answer)
    for verbs, thing, answer in (
        (
            r"\bpay\b",
            r"^(?!.*\b(?:on|rent|lawyers?|advocates?|transport\w*|import\w*)\b).*\bgst\b",
            "You pay GST on the GST portal (gst.gov.in) when you file GSTR-3B. Lemon cannot pay it "
            'for you. Ask me "How much GST do I have to pay?" to see the amount.',
        ),
        (
            r"\b(?:delete|remove)\b",
            r"\b(?:bills?|invoices?)\b",
            'Open Money & Tax, press the bill in the list, then press "Remove bill".',
        ),
        (
            r"\b(?:change|choose|select|switch|set|see|open)\b",
            r"^(?!.*\b(?:sales?|sold|gst|bills?|refund\w*|orders?|profit|spen\w+)\b).*\bmonth\b",
            "Choose the month at the top of Money & Tax.",
        ),
        (
            _PUT_IN,
            r"gstr-?\s?2b|\bcredit\s+file\b",
            'Open Money & Tax, then Monthly Filing, step 2, and press "Upload GST credit file".',
        ),
        (
            rf"{_PUT_IN}|\bconnect\b",
            r"\bbank\b",
            'Open Setup, then Connected Accounts, and press "Upload bank file".',
        ),
        (
            _CHANGE,
            r"^(?!.*\b(?:supplier|vendor)).*(?:\bgstin\b|\bgst\s+(?:number|no\b)|"
            r"\b(?:brand|business)\s+name\b|\baddress\b)",
            "Open Setup, then Your Business.",
        ),
        (
            r"\b(?:switch|change|add|open|select|choose)\b",
            r"\bcompan(?:y|ies)\b|\b(?:another|second|new|other)\s+(?:brand|business)\b",
            "Press your brand name in the menu on the left.",
        ),
        (
            _CHANGE,
            r"\bhsn\b|\btax\s+code|\bgst\s+rate\b",
            'Open Money & Tax, then Helpers, and open "Product tax codes".',
        ),
        (
            _CHANGE,
            r"\bai\b|\bgemini\b",
            'Open Setup, then Connected Accounts, and look for "AI Assistant".',
        ),
        (r"", r"back\s*-?\s*up|\brestore\b", 'Open Setup, then "Backup, Appearance & Sample".'),
        (
            _PUT_IN,
            r"\b(?:amazon|flipkart|blinkit|zepto|meesho|nykaa|unicommerce|easyecom|marketplace)\b",
            'Open Setup, then Connected Accounts, and look for "Marketplaces and invoice apps".',
        ),
        (_PUT_IN, r"\bshopify\b|\borders?\b|\bsales\b", _UPLOAD_SALES),
        (
            _PUT_IN,
            r"\b(?:bills?|invoices?)\b",
            'Press "Add bill or file" here in the chat, or open Money & Tax and press '
            '"Add bill or file".',
        ),
    )
)
# Another screen or another person: not for this table.
_HOW_NOT = re.compile(r"\bgmail\b|\be-?mails?\b|\bca\b|\baccountant\b|\bcustomers?\b|\bbuyers?\b")


def _how_to(q: str) -> str | None:
    """Where on screen a thing is added or changed; None when the words name no such thing."""
    if not _HOW_RE.match(q) or _HOW_NOT.search(q):
        return None
    return next(
        (answer for verbs, thing, answer in _HOW_TO if verbs.search(q) and thing.search(q)), None
    )


def small_talk(question: str, *, ai_is_off: bool) -> str | None:
    """Answers that need no books: thanks, hello, where to press, and where data is kept."""
    q = as_one_person(question)
    if not q.strip(" ?!.,"):
        return None
    if _THANKS_RE.match(q):
        return "You're welcome."
    if _HELLO_RE.match(q):
        return WHO_I_AM
    if _DATA_SAFE_RE.search(q):
        kept = "Your books are saved on this computer, not on a Lemon server."
        if ai_is_off:
            return f"{kept} While AI help is off, nothing from your books goes to Google."
        return (
            f"{kept} AI help is on, so some of what is in your books goes to Google. Setup "
            "lists what is sent."
        )
    how = _how_to(q)
    if how is not None:
        return how
    if _PRIVACY_RE.match(q):
        if ai_is_off:
            return (
                "While AI help is off, nothing from your books goes to Google. If you switch "
                "it on, Setup lists what is sent."
            )
        return (
            "AI help is on, so some of what is in your books goes to Google. Setup lists what "
            "is sent."
        )
    return None


def _due_line(row: ChatDueDate, today: date) -> str:
    verb = "was due" if row.due < today else "is due"
    label = month_label(row.period)
    day = day_label(row.due)
    if row.form == "tds":
        return f"TDS you cut in {label} {verb} on {day}."
    if row.form == "gstr2b":
        shows = "appeared" if row.due < today else "appears"
        return f"GSTR-2B for {label} {shows} on the GST portal on {day}."
    if row.form == "tds_return":
        month, year = int(row.period[:2]), int(row.period[2:])
        last = ((month - 1) // 3 + 1) * 3
        first_name = month_label(f"{last - 2:02d}{year}").split(" ")[0]
        return (
            f"The TDS return (Form 140, or Form 144 for suppliers abroad) for {first_name} to "
            f"{month_label(f'{last:02d}{year}')} {verb} on {day}."
        )
    return f"{_FORM_NAMES[row.form]} for {label} {verb} on {day}."


def _late_fee_line(form: str) -> str:
    if form == "tds":
        return "Lemon has no ready figure for paying TDS late. Please ask your CA."
    if form == "gstr1":
        return f"Filing GSTR-1 {_LATE_FEE}."
    return f"Filing GSTR-3B {_LATE_FEE}, plus 18% interest a year on GST you have not paid."


def due_answer(question: str, rows: tuple[ChatDueDate, ...], today: date) -> str:
    """The date asked first, for a late fee the fee first. No figure is worked out here."""
    forms = due_forms(question)
    late = asks_late_fee(question)
    by_form = {row.form: row for row in rows}
    dates = [_due_line(by_form[form], today) for form in forms if form in by_form]
    lines = [_late_fee_line(forms[0]), *[f"- {line}" for line in dates]] if late else dates
    if "other" in forms:
        lines.append(
            "Lemon has no ready due date for that one. Check the income tax portal or ask "
            "your CA."
        )
    if not rows and "other" not in forms:
        lines.append(
            "GSTR-1 is due on the 11th of the next month, GSTR-3B on the 20th, and TDS you "
            "cut on the 7th (March: 30 April)."
        )
    tds = by_form.get("tds")
    if tds is not None and not tds.period.startswith("03"):
        lines.append("TDS cut in March is due on 30 April.")
    if {"gstr1", "gstr3b"} & set(forms):
        lines.append(EVERY_THREE_MONTHS)
    if forms != ("other",):
        lines.append(_DATE_MAY_MOVE)
    return "\n".join(lines)
