"""What a founder's question is about: its topics, its months and the dates it asks for.

Only words are read here. No figure and no saved data is touched, except the supplier names a
caller passes in, so that a question may name a supplier without the word "supplier".
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from src.schema import default_return_period, default_today_ist

# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------

_MONTH_NAME_TO_NUM: dict[str, int] = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4,
    "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9, "october": 10, "oct": 10, "november": 11,
    "nov": 11, "december": 12, "dec": 12,
}
MONTH_ALT = "|".join(sorted(_MONTH_NAME_TO_NUM, key=len, reverse=True))
# A month as a founder types it: a name, "this month", 12/2026 or 122026.
MONTH_WORDS = (
    rf"(?:{MONTH_ALT})\b|(?:0?[1-9]|1[0-2])\s*/\s*20\d{{2}}\b|(?:0[1-9]|1[0-2])20\d{{2}}\b|"
    r"(?:this|last)\s+month\b"
)
_MM_YYYY = r"\b(?P<slash_m>0?[1-9]|1[0-2])\s*/\s*(?P<slash_y>20\d{2})\b"
# A month typed as six digits (012027). An amount or an order number is not a month.
_SIX_DIGITS = (
    r"(?<![\d.,/#₹-])(?<!rs )(?<!rs\. )(?<!₹ )(?<!order )\b(?P<six_m>0[1-9]|1[0-2])"
    r"(?P<six_y>20\d{2})\b(?![\d.,/-]*\d|\s*(?:rupees|rs\b|/-))"
)
_MM_YYYY_RE = re.compile(_MM_YYYY)
_SIX_DIGITS_RE = re.compile(_SIX_DIGITS)
_EXPLICIT_MONTH_YEAR_RE = re.compile(rf"\b({MONTH_ALT})\b\.?\s*,?\s*(\d{{4}})\b")
_BARE_MONTH_RE = re.compile(rf"\b({MONTH_ALT})\b")
# "20 January", "January 20th", "the 11th of Jan": a day, not the month of a return.
_DAY_OF_MONTH_RE = re.compile(
    rf"(?<![-\w./#])\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{MONTH_ALT})\b(?:\s*,?\s*20\d\d\b)?|"
    rf"\b(?:{MONTH_ALT})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?![\d/])(?:\s*,?\s*20\d\d\b)?"
)
_THIS_MONTH_RE = re.compile(r"\bthis\s+month\b|\bis{1,2}\s+mahine(?:y)?\b")
_LAST_MONTH_RE = re.compile(
    r"\blast\s+month\b|\bpich+l[ae]\s+mahine(?:y)?\b|\bpichh?le\s+mahine(?:y)?\b"
)


_PAYS_US_RE = re.compile(r"\b(pays?|paid|owes?|owed|charged?|gives?|gave)\s+us\b")


def as_one_person(text: str) -> str:
    """Lower case, with "we", "our" and "pay us" as "I", "my" and "pay me", as the rules expect."""
    q = " ".join(str(text or "").strip().lower().split())
    q = re.sub(r"\bour\b", "my", re.sub(r"\bwe\b", "i", q))
    return _PAYS_US_RE.sub(r"\1 me", q)


def _clean(question: str) -> str:
    return as_one_person(question)


_MONTH_WORD_RE = re.compile(
    rf"\b(?:this|last|next)\s+month\b|\b(?:{MONTH_ALT})\b|\b(?:0?[1-9]|1[0-2])\s*/\s*20\d\d\b|"
    r"\b(?:0[1-9]|1[0-2])20\d\d\b"
)


def without_months(question: str) -> str:
    """The words without months, so that "GST for Dec" is never read as a product (decor)."""
    return " ".join(_MONTH_WORD_RE.sub(" ", _clean(question)).split())


def says_this_month(question: str) -> bool:
    return bool(_THIS_MONTH_RE.search(_clean(question)))


def drop_this_month(question: str) -> str:
    """The question without "this month", which names no month by itself."""
    return _THIS_MONTH_RE.sub(" ", _clean(question))


def _bare_month(q: str, match: re.Match[str], today: date) -> str:
    """The period of a month named without a year; "" when "may" is only the verb."""
    month_num = _MONTH_NAME_TO_NUM[match.group(1)]
    if match.group(1) == "may" and not re.search(
        r"\b(?:for|in|of|is|and|vs|to)$", q[: match.start()].rstrip()
    ):
        return ""
    year = today.year if month_num <= today.month else today.year - 1
    return f"{month_num:02d}{year:04d}"


def _previous_month(today: date) -> str:
    return default_return_period(today.replace(day=1) - timedelta(days=1))


def asked_return_period(question: str, *, today: date, default: str) -> str:
    """MMYYYY named in the question, else default."""
    q = _DAY_OF_MONTH_RE.sub(" ", _clean(question))
    if not q.strip():
        return default
    digits = _MM_YYYY_RE.search(q)
    if digits:
        return f"{int(digits.group('slash_m')):02d}{digits.group('slash_y')}"
    digits = _SIX_DIGITS_RE.search(q)
    if digits:
        return f"{digits.group('six_m')}{digits.group('six_y')}"
    for match in _EXPLICIT_MONTH_YEAR_RE.finditer(q):
        return f"{_MONTH_NAME_TO_NUM[match.group(1)]:02d}{int(match.group(2)):04d}"
    if _THIS_MONTH_RE.search(q):
        return default_return_period(today)
    if _LAST_MONTH_RE.search(q):
        return _previous_month(today)
    for match in _BARE_MONTH_RE.finditer(q):
        period = _bare_month(q, match, today)
        if period:
            return period
    return default


def named_months(question: str, *, today: date) -> tuple[str, ...]:
    """Every month the question names, in the order named."""
    q = _DAY_OF_MONTH_RE.sub(" ", _clean(question))
    found: list[tuple[int, str]] = []
    for match in _MM_YYYY_RE.finditer(q):
        found.append((match.start(), f"{int(match['slash_m']):02d}{match['slash_y']}"))
    for match in _SIX_DIGITS_RE.finditer(q):
        found.append((match.start(), f"{match['six_m']}{match['six_y']}"))
    for match in _EXPLICIT_MONTH_YEAR_RE.finditer(q):
        month_num = _MONTH_NAME_TO_NUM[match.group(1)]
        found.append((match.start(), f"{month_num:02d}{match.group(2)}"))
    dated = {match.start() for match in _EXPLICIT_MONTH_YEAR_RE.finditer(q)}
    for match in _BARE_MONTH_RE.finditer(q):
        period = _bare_month(q, match, today)
        if period and match.start() not in dated:
            found.append((match.start(), period))
    for match in _THIS_MONTH_RE.finditer(q):
        found.append((match.start(), default_return_period(today)))
    for match in _LAST_MONTH_RE.finditer(q):
        found.append((match.start(), _previous_month(today)))
    return tuple(dict.fromkeys(period for _start, period in sorted(found)))


# ---------------------------------------------------------------------------
# Several months, and single days
# ---------------------------------------------------------------------------

_MONTH_TOKEN = (
    rf"(?:\b(?:{MONTH_ALT})\b\.?(?:\s*,?\s*20\d\d\b)?|\b(?:0?[1-9]|1[0-2])\s*/\s*20\d\d\b)"
)
# "October to December" means every month in it; "and", "vs" and a comma name months.
_RANGE_RE = re.compile(
    rf"(?P<a>{_MONTH_TOKEN})\s*(?:\bto\b|\btill\b|\buntil\b|\bthrough\b|\bse\b|-|\u2013|\u2014)\s*"
    rf"(?P<b>{_MONTH_TOKEN})|\bbetween\s+(?P<c>{_MONTH_TOKEN})\s+and\s+(?P<d>{_MONTH_TOKEN})"
)
_QUARTER_RE = re.compile(r"\b(this|current|last|previous)\s+quarter\b")
# Q3, "third quarter": a quarter of the year from April, as GST counts them.
_NAMED_QUARTER_RE = re.compile(r"\bq([1-4])\b|\b(first|second|third|fourth)\s+quarter\b")
_QUARTER_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4}
_COUNT_WORDS = {"two": 2, "three": 3, "four": 4, "six": 6, "twelve": 12}
_LAST_N_RE = re.compile(
    r"\b(?:last|past|previous)\s+(\d{1,2}|" + "|".join(_COUNT_WORDS) + r")\s+months\b"
)
_FY_RE = re.compile(r"\b(?:fy\s*)?(20\d\d)\s*[-/\u2013]\s*(?:20)?(\d\d)\b")
_THIS_YEAR_RE = re.compile(
    r"\b(?:this|current)\s+(?:financial\s+)?(?:year|fy)\b|\byearly\b|\bannual\w*\b|"
    r"\b(?:for|in|of)\s+the\s+(?:financial\s+)?year\b|\byear\s+to\s+date\b|\bytd\b|"
    r"\b(?:year|year's)\s+total\b|\bwhole\s+year\b"
)
_LAST_YEAR_RE = re.compile(r"\b(?:last|previous)\s+(?:financial\s+)?(?:year|fy)\b")
_DAY_WORD_RE = re.compile(r"\btoday(?:'s)?\b|\byesterday\b|\b(?:this|last)\s+week\b|\baaj\b")


def _month_at(year: int, month: int) -> str:
    """The period of a month counted from the year: month 0 is December of the year before."""
    return f"{(month - 1) % 12 + 1:02d}{year + (month - 1) // 12:04d}"


def _months_between(first: tuple[int, int], last: tuple[int, int]) -> tuple[str, ...]:
    """Every month from (year, month) to (year, month), at most three years of them."""
    count = (last[0] - first[0]) * 12 + last[1] - first[1] + 1
    return tuple(_month_at(first[0], first[1] + step) for step in range(max(0, min(count, 36))))


def _token_parts(token: str) -> tuple[int, int]:
    """(month, year) of "october", "october 2026" or "10/2026"; year 0 when not said."""
    digits = _MM_YYYY_RE.search(token)
    if digits:
        return int(digits["slash_m"]), int(digits["slash_y"])
    name = _BARE_MONTH_RE.search(token)
    year = re.search(r"20\d\d", token)
    return _MONTH_NAME_TO_NUM[name.group(1)] if name else 1, int(year.group(0)) if year else 0


def _range_months(q: str, today: date) -> tuple[str, ...]:
    match = _RANGE_RE.search(q)
    if match is None:
        return ()
    first, last = _token_parts(match["a"] or match["c"]), _token_parts(match["b"] or match["d"])
    end_year = last[1] or (today.year if last[0] <= today.month else today.year - 1)
    start_year = first[1] or (end_year if first[0] <= last[0] else end_year - 1)
    return _months_between((start_year, first[0]), (end_year, last[0]))


def period_months(question: str, *, today: date) -> tuple[str, ...]:
    """Every month of a range, a quarter, the last N months or a year from April; else ()."""
    q = _DAY_OF_MONTH_RE.sub(" ", _clean(question))
    months = _range_months(q, today)
    if len(months) >= 2:
        return months
    quarter = _QUARTER_RE.search(q)
    if quarter:
        first = (today.month - 1) // 3 * 3 + 1
        if quarter.group(1) in ("last", "previous"):
            first -= 3
        return tuple(_month_at(today.year, first + step) for step in range(3))
    last_n = _LAST_N_RE.search(q)
    if last_n:
        count = _COUNT_WORDS.get(last_n.group(1)) or int(last_n.group(1))
        if 2 <= count <= 36:
            return tuple(_month_at(today.year, today.month - step) for step in range(count, 0, -1))
    fiscal = today.year if today.month >= 4 else today.year - 1
    named = _FY_RE.search(q)
    numbered = _NAMED_QUARTER_RE.search(q)
    if numbered:
        number = int(numbered.group(1) or _QUARTER_WORDS[numbered.group(2)])
        year = int(named.group(1)) if named else fiscal
        # Without a year: the newest such quarter that has begun.
        if not named and date(year + (number == 4), (number * 3) % 12 + 1, 1) > today:
            year -= 1
        return tuple(_month_at(year, number * 3 + step) for step in range(1, 4))
    if named and int(named.group(2)) == (int(named.group(1)) + 1) % 100:
        start = int(named.group(1))
    elif _THIS_YEAR_RE.search(q):
        start = fiscal
    elif _LAST_YEAR_RE.search(q):
        start = fiscal - 1
    else:
        return ()
    return _months_between((start, 4), (start + 1, 3))


def single_day_period(question: str, *, today: date) -> str:
    """The month of the day or week the words ask about ("today", "5 December"), or ""."""
    q = _clean(question)
    if _DAY_WORD_RE.search(q):
        back = 1 if "yesterday" in q else 7 if "last week" in q else 0
        return default_return_period(today - timedelta(days=back))
    day = _DAY_OF_MONTH_RE.search(q)
    if day is None:
        return ""
    month, year = _token_parts(day.group(0))
    if not re.search(r"20\d\d", day.group(0)):
        year = today.year if month <= today.month else today.year - 1
    return f"{month:02d}{year:04d}"


_BEST_MONTH_RE = re.compile(r"\b(?:best|highest|strongest|top)\s+(?:sales\s+)?month\b")
_WORST_MONTH_RE = re.compile(r"\b(?:worst|lowest|weakest|slowest)\s+(?:sales\s+)?month\b")
_EVERY_MONTH_RE = re.compile(
    r"\bby\s+month\b|\bmonth\s*wise\b|\b(?:each|every)\s+month\b|\bmonth\s+(?:by|on)\s+month\b|"
    r"\bmonthly\s+sales\b"
)
_CALENDAR_YEAR_RE = re.compile(r"\b(?:in|for|of|during|year)\s+(20\d\d)\b(?![-/])")
_MONTHLY_FIGURE_RE = re.compile(
    r"\b(?:sales?|sell|sells|selling|sold|revenue|turnover|bikri|gst|tax|credit|itc|"
    r"spen[dt]\w*|expenses?|bills?|purchases?|compar\w*|vs|versus)\b"
)


def _about_one_thing(q: str) -> bool:
    """A shop, a kind of bill, refunds or courier money: a total of all of it would mislead."""
    return bool(
        MARKETPLACE_RE.search(q)
        or COD_RE.search(q)
        or WEIGHT_RE.search(q)
        or _REFUND_RE.search(q)
        or _UNPAID_RE.search(q)
        or words_of(q).intersection(AD_BRANDS)
        or bill_kind(q)
    )


def months_asked(question: str, *, today: date) -> tuple[str, tuple[str, ...]]:
    """("period"/"months", the months), ("all"/"best"/"worst", ()), ("year", (yyyy,)) or ("", ())."""
    q = _clean(question)
    if re.search(r"\btds\b", q) or is_deadline_question(q):
        return "", ()
    if _BEST_MONTH_RE.search(q):
        return "best", ()
    if _WORST_MONTH_RE.search(q):
        return "worst", ()
    if not _MONTHLY_FIGURE_RE.search(q):
        return "", ()
    period = period_months(q, today=today)
    if period:
        return ("", ()) if _about_one_thing(q) else ("period", period)
    months = named_months(q, today=today)
    if len(months) >= 2:
        return "months", months
    if _EVERY_MONTH_RE.search(q):
        return "all", ()
    year = _CALENDAR_YEAR_RE.search(q)
    if year and not months and not re.search(r"\b(?:fy|financial)\b", q):
        return "year", (year.group(1),)
    return "", ()


# ---------------------------------------------------------------------------
# Due dates
# ---------------------------------------------------------------------------

_DEADLINE_CONTEXT_RE = re.compile(
    r"\b(gstr[- ]?[123][ab]?|gst|tds|tcs|itr|income\s+tax|return|advance\s+tax|"
    r"late\s+fee|deposit|filing)\b"
)
_DEADLINE_WORD_RE = re.compile(
    r"\b(due|due\s+date|last\s+date|deadline|kab\s+tak|when\s+(?:is|are|do|must|should))\b"
)
_LATE_FILING_RE = re.compile(
    r"\blate\s+(?:fees?|filing)\b|\bfil(?:e|es|ed|ing)\b.{0,30}\blate\b|"
    r"\blate\b.{0,30}\bfil(?:e|ed|ing)\b|"
    r"\bmiss(?:ed|es)?\s+(?:the\s+|a\s+)?(?:20th|11th|due\s+date|deadline|filing\s+date|last\s+date)|"
    r"\bif\s+i\s+miss\b.{0,20}\b(?:date|deadline|filing|return|20th|11th)\b"
)
_TDS_FORM_REF_RE = re.compile(r"\bform\s*(?:26q|27q|16a|140|144|131|15ca|15cb)\b")


def asks_late_fee(question: str) -> bool:
    q = _clean(question)
    return bool(_LATE_FILING_RE.search(q)) and not re.search(r"\b(?:supplier|vendor)s?\b", q)


_FOR_THIS_MONTH_RE = re.compile(r"\bfor\s+this\s+month\b|\bthis\s+month'?s\b")


def due_period(question: str, *, today: date) -> str:
    """The month a due-date question names; "" asks for the next date that falls due.

    "Due this month" asks for a date, not for this month's return.
    """
    q = _clean(question)
    if _FOR_THIS_MONTH_RE.search(q):
        return default_return_period(today)
    return asked_return_period(drop_this_month(q), today=today, default="")


def is_deadline_question(question: str) -> bool:
    """True when the founder asks when a GST/TDS/ITR filing or deposit is due, or what
    filing late costs."""
    raw = _clean(question)
    if asks_late_fee(raw):
        return True
    has_tds_form_ref = bool(_TDS_FORM_REF_RE.search(raw))
    has_tax_ref = bool(
        re.search(
            r"\b(gstr|gst|tds|tcs|itr|return|income\s+tax|advance\s+tax)\b|gstr[- ]?\w+", raw
        )
    )
    return bool(
        _DEADLINE_WORD_RE.search(raw)
        and (has_tax_ref or has_tds_form_ref)
        and (_DEADLINE_CONTEXT_RE.search(raw) or has_tds_form_ref)
    )


def due_forms(question: str) -> tuple[str, ...]:
    """Which dates a due-date question asks for, the asked one first."""
    q = _clean(question)
    forms: list[str] = []
    if re.search(r"\b(?:26q|27q|140|144)\b|\btds\s+returns?\b", q):
        forms.append("tds_return")
    elif re.search(r"\btds\b", q):
        forms.append("tds")
    if re.search(r"\bgstr[- ]?3b\b", q):
        forms.append("gstr3b")
    if re.search(r"\bgstr[- ]?1\b", q):
        forms.append("gstr1")
    if re.search(r"\bgstr[- ]?2b\b", q):
        forms.append("gstr2b")
    if re.search(r"\b(?:itr|income\s+tax|advance\s+tax|tcs)\b", q):
        forms.append("other")
    if asks_late_fee(q) and not forms:
        return "gstr3b", "gstr1", "tds"
    if not forms:
        return "gstr3b", "gstr1"
    if forms == ["gstr3b"]:
        return "gstr3b", "gstr1"
    if forms == ["gstr1"]:
        return "gstr1", "gstr3b"
    return tuple(forms)


# ---------------------------------------------------------------------------
# GST to pay, and whether a return was filed
# ---------------------------------------------------------------------------

_GST_PAYABLE_RE = re.compile(
    r"(?:"
    r"how\s+much\s+(?:gst|tax)\s+(?:"
    r"do\s+i\s+(?:owe|pay|need\s+to\s+pay|have\s+to\s+pay)|"
    r"should\s+i\s+pay|must\s+i\s+pay|need\s+to\s+pay|i\s+owe|"
    r"is\s+(?:payable|due|to\s+pay)|to\s+pay"
    r")|"
    r"what\s+(?:gst|tax)\s+(?:should|do|must|will)\s+i\s+(?:need\s+to\s+|have\s+to\s+)?pay|"
    r"(?:what\s+is\s+)?(?:my\s+)?gst\s+(?:is\s+)?(?:payable|to\s+pay|liability)|"
    r"gst\s+(?:is\s+)?payable|payable\s+gst|"
    r"do\s+i\s+owe\s+(?:any\s+)?gst|"
    r"(?:kitna|kitni|kittna)\s+gst\s+(?:bharna|dena|pay|bharni|hai)|"
    r"gst\s+(?:kitna|kitni)\s+(?:bharna|dena|pay|bharni|hai)|"
    r"gst\s+bharna\s+hai|"
    r"how\s+much\s+(?:igst|cgst|sgst)|"
    r"how\s+much\s+(?:gst|tax)\s+did\s+i\s+pay|"
    r"(?:my\s+)?gst\s+for\s+(?=" + MONTH_WORDS + r")"
    r")\b"
)
_PAY_GOVERNMENT_RE = re.compile(
    r"\bhow\s+much\b.{0,30}\b(?:pay|give)\b.{0,12}\b(?:government|govt?|sarkar)\b"
)
# "GST December", "my gst bill": GST with a month or an amount word, without a verb.
_AMOUNT_WORD_RE = re.compile(
    r"\b(?:owe\w*|pay|paid|payable|amount|total|how\s+much|kitna|kitni|bharna|dena|bill)\b"
)
_NOT_GST_AMOUNT_RE = re.compile(
    r"\b(?:return\w*|fil(?:e|es|ed|ing)|refund\w*|regist\w*|number|no\.|gstin|sales?|sell\w*|sold|"
    r"bills|purchases?|spen[dt]\w*|razorpay|gateway|charge\w*|suppliers?|vendors?|portal|login|"
    r"password|website|notice|penalty|interest|late|"
    r"fine|audit|invoices?|how\s+(?:do|to|can))\b"
)
# Without a clear "GST to pay", every word of the question must be one of these, a month, a
# number, or a single other word: "GST december" asks for the amount, but "A customer returned
# an order from last month, what do I do in GST?" does not.
_GST_AMOUNT_FILLERS = frozenset(
    "a an and any are be been bharna bill dena did do due far for from give had has have hai how i "
    "in is it its ka kab ke ki kitna kitni kya last let's me mera meri month month's months much "
    "my need needs now of on owe owed owes paid pay payable please s show so tax gst tell that the "
    "this to today total amount us was what what's whats when will with year batao hoga bharni".split()
) | frozenset(_MONTH_NAME_TO_NUM)


def _only_asks_an_amount(q: str) -> bool:
    words = re.findall(r"[a-z']+", q)
    return len([word for word in words if word not in _GST_AMOUNT_FILLERS]) <= 1


# "GST I owe on X" is about the founder's GST only when X is their own sales or a month.
_OWN_SALES_TARGET_RE = re.compile(
    r"\b(?:sales?|orders?|shopify|amazon|flipkart|stores?|shop\s+sales|website|"
    r"business|turnover)\b|\b(?:" + MONTH_WORDS + r")"
)
_ON_FOR_RE = re.compile(r"\b(?:on|for)\b")


def asks_gst_to_pay(question: str, *, today: date | None = None) -> bool:
    """True when the words ask how much GST the founder must pay."""
    q = _clean(question)
    today = today or default_today_ist()
    if not q or is_deadline_question(q) or months_asked(q, today=today)[0]:
        return False
    if re.search(
        r"\b(tds|tcs|itr|income\s+tax|gstr[- ]?[123][ab]?|credit|itc|claim\w*|"
        r"refund|input\s+tax|rate|slab|hsn|percent|rent|lawyer|advocate|"
        r"composition|collect\w*)\b|%",
        q,
    ):
        return False
    if _PAY_GOVERNMENT_RE.search(q):
        return True
    if not _GST_PAYABLE_RE.search(q) and not (
        re.search(r"\bgst\b", q)
        and (_AMOUNT_WORD_RE.search(q) or named_months(q, today=today))
        and not _NOT_GST_AMOUNT_RE.search(q)
        and _only_asks_an_amount(q)
    ):
        return False
    return all(_OWN_SALES_TARGET_RE.search(q[m.end():]) for m in _ON_FOR_RE.finditer(q))


_WHETHER_FILED_RE = re.compile(
    r"\b(?:did|have|has)\s+(?:i|we|my\s+ca)\s+(?:already\s+)?(?:file[d]?|submit(?:ted)?)\b|"
    r"\b(?:is|was|has)\b.*\b(?:return|gst(?:r[- ]?(?:1|3b))?)\b.*\b(?:filed|submitted)\b|"
    rf"\b(?:is|was)\s+(?:my\s+)?(?:{MONTH_ALT})\s+(?:filed|submitted)\b|"
    r"\breturn\s+file[d]?\s+(?:hua|ho\s+gaya|kiya)\b"
)


def asks_whether_filed(question: str) -> bool:
    q = _clean(question)
    # "Has my supplier filed?" is about the supplier.
    return bool(_WHETHER_FILED_RE.search(q)) and not re.search(r"\bwho\b|\b(?:vendor|supplier)s?\b", q)


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------

ORDER_RE = re.compile(r"#\s*([a-z0-9][a-z0-9-]*\d|\d)|\border\s+(?:no\.?\s*|number\s+)?(\d{3,})")
MARKETPLACE_RE = re.compile(r"\b(amazon|flipkart)\b")
COD_RE = re.compile(r"\bcod\b|\bcash\s+on\s+delivery\b|\bshiprocket\b")
WEIGHT_RE = re.compile(r"\bweight\b|\bdispute\w*\b")
FOOD_RE = re.compile(r"\b(?:lunch|food|restaurant|dinner|cafe|meals?)\b")
# "the GST I collected on sales": the GST figure comes first.
GST_ON_SALES_RE = re.compile(r"\b(?:gst|tax)\s+(?:did\s+i\s+)?(?:collect\w*|charge\w*|on)\b")
# Ad platforms a founder names by brand; their bills may carry the company's other name.
AD_BRANDS = {"meta": ("meta", "facebook"), "facebook": ("meta", "facebook"), "google": ("google",)}
# Companies most founders pay, so that "no saved bill from Shiprocket" can be said by name.
PAID_COMPANIES = (*AD_BRANDS, "shiprocket", "razorpay", "amazon", "flipkart", "delhivery")
# The founder's words for the kinds of bill Lemon sorts into.
BILL_KIND_WORDS: dict[str, tuple[str, ...]] = {
    "stock": ("stock", "inventory", "goods", "material", "materials", "fabric"),
    "packaging": ("packaging", "packing", "boxes", "cartons", "labels"),
    "ads": ("ads", "ad", "adverts", "advertising", "marketing"),
    "courier": ("courier", "shipping", "logistics", "delivery", "freight"),
    "software": ("software", "saas", "subscriptions", "apps", "tools"),
    "payment gateway": ("gateway",),
    "food and personal": ("food", "meals", "lunch"),
}

# Words after "spent on" or "paid to" that do not name a kind of bill or a supplier.
_NOT_A_THING = frozenset(
    "a all an and any bill bills credit each everything expenses gst government govt in it its "
    "last month months purchase purchases quarter sales so supplier suppliers tax that the them "
    "these this total vendor vendors which year".split()
) | frozenset(_MONTH_NAME_TO_NUM)
_SPEND_THING_RE = re.compile(
    r"\b(?:spen[dt]\w*|paid|pay|expenses?|kharch\w*|bills?)\s+(?:on|for|to|from)\s+"
    r"(?:(?:my|the|our|a|an)\s+)?([a-z]+)"
)


def bill_kind(question: str) -> str:
    """The kind of bill the words ask about ("packaging", "ads"), or ""."""
    asked = words_of(_clean(question))
    return next(
        (kind for kind, words in BILL_KIND_WORDS.items() if asked.intersection(words)), ""
    )


def unknown_spend_word(question: str) -> str:
    """The word of "spent on <word>" that is no kind of bill, or ""."""
    match = _SPEND_THING_RE.search(_clean(question))
    if match is None or match.group(1) in _NOT_A_THING or bill_kind(match.group(1)):
        return ""
    return match.group(1)


_HELD_RE = re.compile(
    r"\bwhy\b.*\b(?:held|stuck|not\s+counted)\b|\bwhat(?:'s|\s+is)?\s+blocked\b|"
    r"\b(?:credit|itc)\b.*\bmiss(?:ed|ing)?\b|\bmiss(?:ed)?\b.*\b(?:credit|itc)\b|"
    r"\b(?:missing|not)\b.*\b(?:in|from)\s+(?:my\s+)?(?:gstr-?)?2b\b|"
    r"\b(?:credit|itc)\b.*\bheld\b|\bheld\b.*\b(?:credit|itc)\b"
)
_SUPPLIER_WORD_RE = re.compile(r"\b(vendors?|suppliers?)\b")
_NAME_NOISE = frozenset(
    "pvt ltd private limited llp india indian online services service the and co company "
    "works traders enterprises industries solutions".split()
)
_RETURN_NAMED_RE = re.compile(
    rf"\b(?:my|gst|the|this|monthly|{MONTH_ALT})(?:'s)?\s+(?:gst\s+)?return\b|"
    r"\breturn\s+(?:is\s+)?(?:not\s+)?ready\b|\bgstr[- ]?(?:1|3b)\b"
)
# "December return", "status of my return". The plural means returned parcels.
_BARE_RETURN_RE = re.compile(
    rf"^(?:(?:what\s+about|and)\s+)?(?:my\s+|the\s+)?(?:(?:{MONTH_ALT})(?:'s)?\s+|gst\s+)?"
    rf"return(?:\s+(?:for|of)\s+(?:{MONTH_ALT}))?\s*\??$|\breturn\s+status\b|"
    r"\bstatus\s+of\b.*\breturn\b"
)
_RETURN_STATUS_RE = re.compile(
    r"\bready\b|\bmissing\b|\bleft\s+out\b|\bwhy\b.*\bnot\b|\bcan\s+i\s+file\b|\bnot\s+in\b|"
    r"\beverything\s+done\b|\bcomplete\b|\bstop\w*\b|\bblock(?:s|ing|ed)?\b|\bwrong\b"
)
# "Is October ok", "anything wrong with December", "why can't I file".
_MONTH_FINE_RE = re.compile(
    rf"\b(?:is|are|was|were)\s+(?:my\s+)?(?:{MONTH_ALT})(?:'s)?\s+(?:books?\s+|gst\s+|return\s+)?"
    r"(?:ok|okay|fine|done|ready|complete|correct|closed)\b|"
    rf"\bwrong\s+(?:with|in)\s+(?:{MONTH_ALT})\b|"
    r"\bwhy\b.*\b(?:can'?t|cannot|can\s+not)\b.*\bfile\b"
)
_ORDERS_MISSING_RE = re.compile(
    r"\borders?\b.*\b(?:missing|left\s+out|not\s+in)\b|\b(?:missing|left\s+out)\b.*\borders?\b"
)
_ALL_DONE_RE = re.compile(
    r"\b(?:everything|all)\s+(?:is\s+)?(?:done|ok|okay|fine|good|in\s+order)\b"
)
# "Which orders were charged too little GST": To-Do names them.
_ORDER_PROBLEM_RE = re.compile(
    r"\borders?\b.*\b(?:too\s+(?:little|much)|without\s+(?:gst|tax)|wrong)\b"
)
_WHO_OWES_ME_RE = re.compile(r"\bwho\b.*\bowes?\s+me\b|\bcustomers?\b.*\bnot\s+(?:yet\s+)?paid\b")
_CUSTOMERS_PAID_RE = re.compile(r"\bhow\s+much\b.*\bcustomers?\b.*\bpa(?:y|id)\b")
_CA_HANDOVER_RE = re.compile(
    r"\b(?:give|send|share|hand(?:\s+over)?|download|export|add|invite)\b.*\b(?:ca|cs|accountant)\b|"
    r"\b(?:ca|accountant)\b.*\b(?:bhej\w*|de\s+du|dena)\b|"
    r"\b(?:can|could|does)\s+my\s+(?:ca|accountant)\s+(?:see|access|open|get)\b"
)
_OWN_GSTIN_RE = re.compile(r"\b(?:my|our)\s+(?:gst\s*(?:number|no\b)|gstin)")
_PROFIT_RE = re.compile(
    r"\bprofit\w*\b|\bmunafa\b|\bmake\s+money\b|\bmargins?\b|"
    r"\bhow\s+much\b.*\b(?:did|do|have)\s+i\s+(?:make|made|earn\w*)\b"
)
_UPLOADED_RE = re.compile(
    r"\bupload\w*\b|\b(?:which|what)\s+months?\b|\bdid\s+i\s+(?:add|save|give)\b"
)
_WHO_RE = re.compile(
    r"\bwho\b.*\b(gst|itc|credit|vendor|supplier|money|file|filed|filing|hold\w*)\b"
)
_SUPPLIER_HELD_RE = re.compile(
    r"\b(?:wait\w*|pending|held|hold\w*|stuck|credit|itc|claim\w*|upload\w*|gstr-?2b|report\w*|"
    r"missing|approv\w*)\b"
)
# A supplier's name is about that supplier when the words ask what the brand pays or its bills.
_PAYS_RE = re.compile(
    r"\b(?:bills?|invoices?|spen[dt]\w*|paid\s+to|pay\s+to|did\s+i\s+pay|have\s+i\s+paid|i\s+paid|"
    r"owe\w*|charg\w*|fees?|credit|itc|claim\w*|upload\w*|reverse\s+charge)\b"
)
# "How much GST should I charge on cotton bags": the product, not the supplier Cotton Mill.
_OWN_RATE_RE = re.compile(
    r"\b(?:should|must|can|do|to)\s+(?:i\s+|we\s+)?charge\b|\brates?\b|\bslab\b|\bhsn\b"
)
_SUPPLIER_FILED_RE = re.compile(r"\bfil(?:e|ed|ing)\b|\bgstr-?\s?1\b")
# Money coming in, or orders: a supplier's name then names the courier or the payment company.
_COMES_IN_RE = re.compile(
    r"\b(?:cod|cash|pays?\s+(?:me|us)|paid\s+(?:me|us)|payouts?|settle\w*|came\s+from|sales?|"
    r"sell\w*|sold|orders?|returns?|refunds?|weight|disput\w*)\b|"
    r"\bpayments?\b.{0,30}\b(?:stuck|pending|missing|delayed)\b|"
    r"\b(?:stuck|pending|missing)\b.{0,30}\bpayments?\b"
)
_MONEY_HELD_RE = re.compile(r"\b(?:cod|cash|money|payments?|payouts?|settlements?|paisa)\b")
_FEE_RE = re.compile(
    r"(?=.*\b(?:razorpay|gateway)\b)"
    r"(?=.*\b(?:fees?|charge[sd]?|charging|commission|deduct\w*|i\s+owe)\b)"
)
_WHERE_MONEY_RE = re.compile(
    r"\bwhere(?:'s|\s+is|\s+are)\b.*\b(?:money|payments?|payouts?)\b|\bpaisa\s+kahan\b"
)
_BILL_LIST_RE = re.compile(
    r"\b(?:show|list|see)\b.*\bbills?\b|\bmy\s+bills?\s+(?:for|of|in|from)\b|"
    r"\b(?:how\s+many|number\s+of)\s+bills\b|\b(?:total|how\s+much)\b.*\bbills\b|"
    rf"\ball\s+(?:of\s+)?(?:my\s+|the\s+)?bills\b|\b(?:{MONTH_ALT})\s+bills\b"
)
_NOT_A_BILL_LIST_RE = re.compile(
    r"\b(?:credit|itc|gstr-?2b|missing|held|waiting|approv\w*|spen[dt]\w*)\b|"
    r"\bgst\s+(?:is\s+)?(?:on|in)\b"
)
_CLAIM_THING_RE = re.compile(
    r"\b(?:can|could|may)\s+i\s+(?:claim|get|take)\b.*?\b(?:on|for)\s+"
    r"(?:(?:a|an|my|our|the|this|these|last)\s+)*([a-z]+)"
)
_TDS_RE = re.compile(r"\btds\b")
_GST_REFUND_RE = re.compile(
    r"\b(?:gst|tax|itr|income[- ]tax)\s+refund|\brefund\s+(?:claim|of\s+gst|of\s+itc)|"
    r"\bclaim\w*\s+(?:a\s+|my\s+|gst\s+)?refund"
)
_REFUND_RE = re.compile(
    r"\brefund\w*\b|\breturned\b|\bsales\s+returns?\b|\bcredit\s+notes?\b|\brto\b|"
    r"\bcustomers?\b.*\breturn\w*\b|\b(?:amazon|flipkart)(?:'s)?\s+returns\b|"
    r"\breturns\s+(?:on|from)\s+(?:amazon|flipkart)\b|"
    rf"\b(?:{MONTH_ALT})(?:'s)?\s+returns\b|\breturns\s+(?:in|this|last)\b"
)
_RETURNS_COUNT_RE = re.compile(r"\b(?:how\s+many|number\s+of)\s+returns\b")
_UNPAID_RE = re.compile(
    r"\bunpaid\s+orders?\b|"
    r"\b(?:razorpay|gateway|payment)\b.*\b(?:not|hasn'?t|has\s+not|yet|pending|stuck|missing)\b|"
    r"\bpayments\b.*\bmissing\b|\bmissing\b.*\b(?:razorpay|gateway|payments?)\b|"
    r"\b(?:not|hasn'?t|haven'?t)\b.*\b(?:paid\s+me|reached\s+(?:my|the)\s+bank|settled)\b|"
    r"\borders?\b.*\bnot\s+(?:yet\s+)?(?:paid|received|reached|settled)\b"
)
_BANK_RE = re.compile(
    r"\bbank\b|\bpayouts?\b|\bsettlements?\b|\brazorpay\b|"
    r"\bmoney\b.*\b(?:came|come|reached|got|received)\b"
)
_TOP_SUPPLIERS_RE = re.compile(
    r"\b(?:biggest|largest|top|main)\b.*\b(?:suppliers?|vendors?)\b|"
    r"\b(?:suppliers?|vendors?)\b.*\b(?:biggest|largest|most)\b"
)
_SPEND_RE = re.compile(
    r"\bspen[dt]\w*\b|\bexpenses?\b|\bpurchases?\b|\bbought\b|\bkharch\w*\b|"
    r"\b(?:paid|pay|payment|payments)\s+(?:to|for)\b|\bbills?\s+from\b|"
    # "How much did I pay Loom Works": a payment to someone, not a tax.
    r"\bhow\s+much\s+(?:did|have)\s+i\s+(?:paid|pay)\b(?!.*\b(?:gst|[ics]gst|tax|tds)\b)|"
    r"\bcharged?\s+me\b"
)
_SEC17_RE = re.compile(
    rf"(?:{FOOD_RE.pattern}|(?<!\w)17\s*[\.\(]?\s*5\)?(?!\w))"
)
_REVERSE_CHARGE_RE = re.compile(
    r"\b(rcm|reverse\s+charge|usd|foreign\s+saas|meta|facebook|194c|fx)\b"
)
_ORDER_COUNT_RE = re.compile(
    r"\bhow\s+many\s+orders\b|\bnumber\s+of\s+orders\b|\borders?\s+count\b|\bkitne\s+orders?\b"
)
_SALES_RE = re.compile(r"\b(sales|sale|sell|sells|selling|sold|revenue|turnover|bikri|orders?)\b")
_COLLECTED_RE = re.compile(
    r"\b(?:gst|tax)\b.*\bcollect\w*\b|\bcollect\w*\b.*\b(?:gst|tax)\b|"
    r"\b(?:gst|tax)\s+did\s+i\s+charge\b"
)
_CREDIT_RE = re.compile(r"\b(itc|gstr-?2b|gstr-?3b|tax\s+credit|gst\s+credit|input\s+tax)\b")
_CLAIM_RE = re.compile(r"\b(credit|claim\w*)\b")
_TODO_RE = re.compile(
    r"\b(approv\w*|queue|blurry|smudge\w*|review|todo|to-do|to\s+do\s+list|action\s+items?)\b|"
    r"\bwhat\s+(?:do|should)\s+i\s+(?:have\s+to\s+|need\s+to\s+)?do\b|\bfix\s+first\b|"
    r"\bwhat(?:'s|\s+is)?\s+next\b|\bany\s+(?:problems?|issues?)\b|\bkaam\s+baa?ki\b"
)
_WAITING_RE = re.compile(r"\b(pending|wait\w*|baaki)\b")
_VENDOR_RE = re.compile(
    r"\b(vendor\w*|supplier\w*|whatsapp|nudge\w*|gstr-?1|mismatch\w*|follow\s*up|holding\s+up)\b"
)
_HOLDING_RE = re.compile(r"\b(hold\w*|stuck|held)\b")
_LEDGER_RE = re.compile(r"\b(balance\w*|debit|tally|zoho|ledger|audit\s+trail|dr\s*==\s*cr)\b")

_INTENT_TOPICS = {
    "pending_approvals": ("todo",),
    "vendor_gstr1_followups": ("vendor",),
    "sec_17_5_blocked_itc": ("sec17",),
    "foreign_rcm_and_tds": ("reverse_charge",),
    "gst_credit_and_payable": ("credit",),
    "sales_cod_and_payouts": ("sales", "courier"),
    "ca_pack_and_books": ("ledger",),
}

# Topics whose month is chosen by what is saved of this kind, besides sales.
# Topics where a single day asked has to be answered with its month.
DAY_TOPICS = frozenset(
    {
        "bank", "bill_list", "courier", "marketplace", "order_count", "refunds", "sales", "spend",
        "top_suppliers", "unpaid",
    }
)

# What Lemon does not work out: the words, what to call it, and the nearest topics.
_NOT_WORKED_OUT: tuple[tuple[re.Pattern[str], str, tuple[str, ...]], ...] = tuple(
    (re.compile(pattern), what, topics)
    for pattern, what, topics in (
        (r"\baverage\s+(?:order\s+)?(?:value|size|sale)\b|\baov\b", "average order value", ("sales",)),
        (
            r"\b(?:top|best)[\s-]*(?:selling\s+)?(?:product|item|sku)s?\b|\bbest[\s-]*sell\w+|"
            r"\bsells?\s+(?:the\s+)?(?:most|best)\b",
            "top selling product",
            ("sales",),
        ),
        (
            r"\b(?:how\s+many|number\s+of|total)\s+(?:\w+\s+)?customers\b",
            "number of customers",
            ("order_count",),
        ),
        (r"\bcancel\w*\b.*\borders?\b|\borders?\b.*\bcancel\w*", "cancelled orders", ("order_count",)),
        (
            r"\b(?:how\s+many|number\s+of)\s+(?:cod|cash\s+on\s+delivery)\s+orders\b",
            "number of cash on delivery orders",
            ("courier",),
        ),
        (r"\b(?:rto|return)\s+(?:rate|percent\w*)\b", "return rate", ("refunds",)),
        (
            r"\bhow\s+much\b.*\bcustomers?\b.*\b(?:pay|paid)\b.*\b(?:shipping|delivery)\b",
            "shipping income",
            ("sales",),
        ),
        (
            r"\b(?:cod|cash\s+on\s+delivery)\s+sales\b|\b(?:sell|sold)\b.*\b(?:cod|cash\s+on\s+delivery)\b",
            "cash on delivery sales",
            ("courier",),
        ),
        (
            r"(?=.*\bamazon\b)(?=.*\b(?:fees?|commission|charge[sd]?)\b)",
            "Amazon fees",
            ("marketplace", "market_bills"),
        ),
        (
            r"(?=.*\bflipkart\b)(?=.*\b(?:fees?|commission|charge[sd]?)\b)",
            "Flipkart fees",
            ("marketplace", "market_bills"),
        ),
    )
)


def not_worked_out(question: str) -> tuple[str, tuple[str, ...]]:
    """(what Lemon does not work out, the nearest topics), or ("", ())."""
    q = _clean(question)
    for pattern, what, topics in _NOT_WORKED_OUT:
        if pattern.search(q):
            return what, topics
    return "", ()


BILL_TOPICS = frozenset(
    {
        "spend", "top_suppliers", "reverse_charge", "sec17", "profit", "credit", "held",
        "bill_list",
    }
)


def words_of(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def name_words(name: str) -> set[str]:
    """The words that tell one supplier's name from another."""
    return {word for word in words_of(name) if len(word) > 2 and word not in _NAME_NOISE}


def _first_word(name: str) -> str:
    return next(
        (w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) > 2 and w not in _NAME_NOISE),
        "",
    )


def suppliers_in(question: str, suppliers: tuple[str, ...]) -> list[str]:
    """The saved suppliers the question is about.

    A whole name (without "Pvt Ltd" and such) is enough. The first word of a name is enough
    when the words ask what the brand pays or about its bills. Never for money coming in.
    """
    q = _clean(question)
    filed = bool(_SUPPLIER_FILED_RE.search(q))
    if _COMES_IN_RE.search(q) and not (filed or re.search(r"\b(?:bills?|invoices?)\b", q)):
        return []
    asked = words_of(q)
    names = tuple(dict.fromkeys(suppliers))
    whole = [name for name in names if (key := name_words(name)) and key <= asked]
    if whole or _OWN_RATE_RE.search(q) or not (filed or _PAYS_RE.search(q)):
        return whole
    return [name for name in names if _first_word(name) in asked]


def question_topics(
    question: str,
    routed_intent: str | None = None,
    suppliers: tuple[str, ...] = (),
    *,
    today: date | None = None,
) -> tuple[str, ...]:
    """What the question is about. A more specific topic takes the place of a wider one."""
    q = _clean(question)
    today = today or default_today_ist()
    if ORDER_RE.search(q):
        return ("order",)
    nearest = not_worked_out(q)[1]
    if nearest:
        return nearest
    if _FEE_RE.match(q) and not re.search(r"\b(?:bills?|invoices?|credit|itc|claim\w*)\b", q):
        return ("gateway_fees",)
    if _CA_HANDOVER_RE.search(q):
        return ("ca_handover",)
    if _WHO_OWES_ME_RE.search(q):
        return ("unpaid", "courier")
    if _ORDER_PROBLEM_RE.search(q):
        return ("todo",)
    if _OWN_GSTIN_RE.search(q):
        return ("gstin",)
    named = suppliers_in(q, suppliers)
    if asks_whether_filed(q) and not named:
        return ("filed",)
    if _PROFIT_RE.search(q):
        return ("profit",)
    supplier_word = bool(_SUPPLIER_WORD_RE.search(q))
    if named and not _TDS_RE.search(q):
        if _REVERSE_CHARGE_RE.search(q) and re.search(r"\breverse\s+charge\b|\brcm\b", q):
            return ("reverse_charge",)
        if _SUPPLIER_HELD_RE.search(q) or _SUPPLIER_FILED_RE.search(q):
            return ("supplier_held",)
        only_name = words_of(q) <= {"bill", "bills"}.union(*(words_of(name) for name in named))
        return ("bill_list",) if only_name or _BILL_LIST_RE.search(q) else ("spend",)
    if _UPLOADED_RE.search(q) and not (supplier_word or _WHO_RE.search(q)):
        return ("uploaded",)
    if _ALL_DONE_RE.search(q):
        return ("return_status",)
    money_held = _MONEY_HELD_RE.search(q) and not re.search(r"\b(?:credit|itc|gst)\b", q)
    if _HELD_RE.search(q) and not (money_held or supplier_word or _WHO_RE.search(q)):
        return ("held",)
    return_status = not supplier_word and (
        bool(_ORDERS_MISSING_RE.search(q))
        or bool(_MONTH_FINE_RE.search(q))
        or bool(_BARE_RETURN_RE.search(q))
        or bool(_RETURN_NAMED_RE.search(q) and _RETURN_STATUS_RE.search(q))
    )
    if return_status:
        return ("return_status",)
    if months_asked(q, today=today)[0]:
        return ("by_month",)
    if _WHERE_MONEY_RE.search(q) and not MARKETPLACE_RE.search(q):
        return ("bank", "unpaid")
    if _BILL_LIST_RE.search(q) and not (_NOT_A_BILL_LIST_RE.search(q) or bill_kind(q)):
        return ("bill_list",)
    sec17 = bool(_SEC17_RE.search(q))
    thing = _CLAIM_THING_RE.search(q)
    if thing and not sec17 and thing.group(1) not in _NOT_A_THING and _CLAIM_RE.search(q):
        return ("no_rule",)

    topics: list[str] = []
    # "Compare Amazon and Shopify sales": the sales answer names both.
    both = bool(re.search(r"\bshopify\b", q) and _SALES_RE.search(q))
    marketplace = bool(MARKETPLACE_RE.search(q)) and not both
    refund = bool(_REFUND_RE.search(q) or _RETURNS_COUNT_RE.search(q)) and not (
        _GST_REFUND_RE.search(q) or re.search(r"\bgst\s+returns?\b|\bfil(?:e|ed|ing)\b|gstr", q)
    )
    unpaid = bool(_UNPAID_RE.search(q))
    top_suppliers = bool(_TOP_SUPPLIERS_RE.search(q))
    spend = bool(_SPEND_RE.search(q)) and not top_suppliers
    cod = bool(COD_RE.search(q) or WEIGHT_RE.search(q))
    tds = bool(_TDS_RE.search(q))
    bank_word = bool(_BANK_RE.search(q))
    gst_to_pay = asks_gst_to_pay(q, today=today)
    spend = spend and not gst_to_pay
    if marketplace and refund:
        return ("refunds",)
    money_topic = refund or unpaid or cod or bank_word

    if tds:
        topics.append("tds")
    if top_suppliers:
        topics.append("top_suppliers")
    if spend and not tds:
        topics.append("spend")
    if marketplace and not spend:
        topics.append("marketplace")
    if refund:
        topics.append("refunds")
    if unpaid and not marketplace:
        topics.append("unpaid")
    # "What did Shiprocket charge me" is about its bills, not about cash on delivery.
    if cod and not (spend and not re.search(r"\bcod\b|\bcash\b|\bweight\b|\bdisput\w*", q)):
        topics.append("courier")
    if bank_word and not (marketplace or unpaid or spend or refund):
        topics.append("bank")
    if _ORDER_COUNT_RE.search(q) and not marketplace:
        topics.append("order_count")
    elif (
        _SALES_RE.search(q) or _COLLECTED_RE.search(q) or _CUSTOMERS_PAID_RE.search(q)
    ) and not (marketplace or money_topic or spend):
        topics.append("sales")
    if sec17:
        topics.append("sec17")
    if _REVERSE_CHARGE_RE.search(q) and not (spend or tds or top_suppliers):
        topics.append("reverse_charge")
    if gst_to_pay:
        topics.append("gst_to_pay")
    elif not (sec17 or refund) and (_CREDIT_RE.search(q) or _CLAIM_RE.search(q)):
        topics.append("credit")
    vendor = (
        bool(_VENDOR_RE.search(q))
        or bool(_WHO_RE.search(q))
        or bool(_HOLDING_RE.search(q) and not money_topic)
    )
    if vendor and not (top_suppliers or spend):
        topics.append("vendor")
    if _TODO_RE.search(q) or (_WAITING_RE.search(q) and not money_topic):
        topics.append("todo")
    if _LEDGER_RE.search(q):
        topics.append("ledger")
    if not topics and routed_intent in _INTENT_TOPICS:
        topics.extend(_INTENT_TOPICS[routed_intent])
    return tuple(topics)
