"""What Lemon may do on a website by itself, what it asks about, and what it never does.

Pure word rules, with no AI in them, so a page or a model can never talk Lemon out of them.
Never: passwords, one-time codes, picture codes, Aadhaar, card details, digital signatures, and
anything that pays. The founder does those. Asked first: anything that sends, saves or deletes.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# (what a field or button is called, how Lemon names it to the founder)
_SECRETS: tuple[tuple[str, str], ...] = (
    (r"captcha|\bturnstile\b|\b(not|i m not) a robot\b|\bare human\b", "a picture code"),
    (r"\botp\w*|\w+otp\d*\b|\b(2fa|mfa)\b|\bone time (password|pass ?code|code|pin)\b", "a one-time code"),
    (r"\b(verification|security|authentication|auth|login|sms) (code|pin)\b", "a one-time code"),
    (r"password|passwd|\b(passcode|passphrase|pwd|pass word)\b", "a password"),
    (r"aadhaa?r|\b(uidai|vid number|biometric)\b", "Aadhaar details"),
    (r"\b(cvv|cvc|csc|cardnumber|cardno|ccnumber|upi id|vpa)\b", "payment details"),
    (r"\b(card|cc|debit|credit) (number|no|num|exp|expiry|csc|name|holder)\b", "payment details"),
    (r"\bname on card\b|\b(net ?banking|bank) (user|login|id)\b", "payment details"),
    (r"\b(mpin|dsc|emsigner)\b|\bdigital signature\b|\b(e ?sign|esign)\b", "a digital signature or PIN"),
    # A PIN, but not the PIN code of an address.
    (r"\bpin\b(?! ?codes?\b)", "a PIN"),
)
_SECRET_AUTOCOMPLETE = {
    "current-password": "a password",
    "new-password": "a password",
    "one-time-code": "a one-time code",
}

# Buttons that move money. A menu called "Payments" is only a page to look at.
_PAYS = re.compile(
    r"^(pay|buy|donate|recharge|withdraw|repay|top ?up|transfer|send money|send payment)\b"
    r"|\b(place|confirm|complete|submit) (your |the |my )?(order|payment|purchase|booking|transfer)\b"
    r"|\b(proceed to|confirm and|agree and|continue to|make|authori[sz]e) (pay|payment)\b"
    r"|\b(add|send) (money|funds)\b|\bstart (your )?(paid )?(subscription|membership)\b"
    r"|\bbuy now\b|\bpay now\b",
)
_SIGNS = re.compile(r"\b(file|submit) (with|using) (dsc|evc)\b|\bfile (gstr|return|itr)\b")

# Buttons that send, change or remove something.
_CHANGES = re.compile(
    r"\b(submit|send|post|publish|tweet|reply|share|invite|delete|remove|erase|discard|clear all"
    r"|confirm|approve|reject|accept|agree|authori[sz]e|allow|grant|enable|disable|activate"
    r"|deactivate|sign up|register|create|subscribe|unsubscribe|file|finali[sz]e|save|update"
    r"|upload|import|checkout|check out|reserve|book|apply now|cancel (order|subscription|plan"
    r"|membership|booking)|close account|disconnect|revoke|log ?out|sign ?out|archive|move to trash"
    r"|issue|refund|dispatch|ship|hire|follow|proceed)\b"
)
# A link is mostly a way to another page. Only these do something by themselves.
_LINK_CHANGES = re.compile(
    r"\b(delete|remove|unsubscribe|confirm|approve|accept|authori[sz]e|log ?out|sign ?out"
    r"|deactivate|revoke|disconnect|cancel (order|subscription|plan|membership|booking))\b"
)
# Saying no to optional cookies changes nothing for the founder.
_DECLINES_COOKIES = re.compile(r"^(reject|decline|refuse)( all)?( optional| non essential)?( cookies)?$")
_LONGEST_BUTTON_WORDS = 8

_SPLIT_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def plain_words(text: str) -> str:
    """ "txtOtpCode" and "OTP-code" both become words: "txt otp code", "otp code"."""
    spaced = _SPLIT_CAMEL.sub(" ", str(text or ""))
    return " ".join(re.findall(r"[a-z0-9]+", spaced.lower()))


def secret_in(*names: str, field_type: str = "", autocomplete: str = "") -> str:
    """What the founder must type themselves in this field, or "" when Lemon may fill it."""
    if field_type.strip().lower() == "password":
        return "a password"
    for token in autocomplete.lower().split():
        if token in _SECRET_AUTOCOMPLETE:
            return _SECRET_AUTOCOMPLETE[token]
        if token.startswith("cc-"):
            return "payment details"
    for name in names:
        words = plain_words(name)
        for pattern, called in _SECRETS:
            if re.search(pattern, words):
                return called
    return ""


def founder_only(label: str) -> str:
    """Why the founder must press this button themselves, or "" when they need not."""
    words = plain_words(label)
    if _PAYS.search(words):
        return "It pays or places an order."
    if _SIGNS.search(words):
        return "It files or signs in your name."
    called = secret_in(label)
    return f"It asks for {called}." if called else ""


def changes_something(label: str, *, is_link: bool = False, submits: bool = False) -> bool:
    """True when pressing this sends, saves or removes something, so Lemon asks first."""
    if submits:
        return True
    words = plain_words(label)
    if len(words.split()) > _LONGEST_BUTTON_WORDS or _DECLINES_COOKIES.match(words):
        return False
    return bool((_LINK_CHANGES if is_link else _CHANGES).search(words))


# -- websites ------------------------------------------------------------------------------

_TLDS = (
    "com|in|org|net|io|co|ai|app|dev|shop|store|biz|info|online|site|tech|me|us|uk|eu|xyz|cloud"
)
_SITE_IN_TEXT = re.compile(
    rf"(?<![@\w.-])(?:https?://)?((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:{_TLDS}))(?![\w-]|\.\w|@)"
    r"(?::\d+)?(/[^\s,;\"'<>]*)?",
    re.IGNORECASE,
)
_ASKS_FOR_BROWSER = re.compile(
    r"\b(use|using|open|in|with|from|on)\s+(the |a |my |your )?(web ?)?browser\b", re.IGNORECASE
)
_GO_TO = re.compile(
    r"^\W*(?:(?:hey |hi )?lemon\W+)?(?:please |pls |can you |could you |will you )*"
    r"(?:go to|open|visit|browse|log ?in ?to|sign ?in ?to|search on|look on|check on|head to)\s+"
    r"(?:up )?(?:the |my |our )?(?P<where>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_KNOWN_SITES = re.compile(
    r"\b(amazon|flipkart|myntra|meesho|ajio|nykaa|shopify|razorpay|shiprocket|delhivery|indiamart"
    r"|google|bing|youtube|instagram|facebook|linkedin|website|web ?site|portal|dashboard"
    r"|seller central|seller hub|web ?page)\b",
    re.IGNORECASE,
)


def site_in(text: str) -> str:
    """The first website address the founder wrote, as an https address, or ""."""
    match = _SITE_IN_TEXT.search(text or "")
    if match is None:
        return ""
    path = (match.group(2) or "").rstrip(".)!?")
    return f"https://{match.group(1).lower()}{path}"


def wants_browser(question: str) -> bool:
    """True when the founder asks Lemon to use a website, not a question about their books."""
    text = " ".join((question or "").split())
    if _ASKS_FOR_BROWSER.search(text):
        return True
    going = _GO_TO.match(text)
    if going is None:
        return False
    # Only the first words say where to go: "open my bills from amazon.in" stays in the books.
    where = re.split(r"\s(?:from|and|to|for|about|then|,)\s", going.group("where"))[0]
    where = " ".join(where.split()[:4])
    if re.search(r"\bwebsite (guide|helper)\b", where, re.IGNORECASE):
        return False
    return bool(site_in(where) or _KNOWN_SITES.search(where))


def site_name(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


def is_same_site(host: str, allowed: str) -> bool:
    """ "sell.amazon.in" belongs to an allowed "amazon.in", never the other way round."""
    return host == allowed or host.endswith(f".{allowed}")


# -- private numbers in page text ----------------------------------------------------------

_GROUPED_AADHAAR = re.compile(r"(?<!\d)\d{4}[ -]\d{4}[ -]\d{4}(?![ -]?\d)")
_CARD_LIKE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def _is_card_number(text: str) -> bool:
    digits = [int(ch) for ch in text if ch.isdigit()]
    doubled = [d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits[::-1])]
    return sum(doubled) % 10 == 0


def hide_private_numbers(text: str) -> str:
    """Blank out Aadhaar and card numbers before the text of a page goes to AI."""
    text = _CARD_LIKE.sub(
        lambda m: "[card number hidden]" if _is_card_number(m.group()) else m.group(), text
    )
    return _GROUPED_AADHAAR.sub("[12-digit ID hidden]", text)
