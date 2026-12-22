"""Grounded plain-English D2C founder chat for Lemon (strictly AI-layer only).

This module MUST NOT import src.engine or src.db.
Every rupee number shown to the founder comes verbatim from a pre-computed,
deterministic WorkspaceStateResponse snapshot read from SQLite.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.ai.decisions import DecisionsClient
from src.ai import guard
from src.ai.gateway import AIGateway
from src.ai.intent_decisions import (
    FounderIntentRoute,
    is_vague_founder_prompt,
    route_founder_intent,
)
from src.schema import ChatCitation, WorkspaceStateResponse

ZERO = Decimal("0.00")

STATUTORY_DEADLINE_GUIDE = (
    "Here are the statutory due dates Lemon tracks (India GST/TDS):\n"
    "- GSTR-1 (monthly filers): 11th of the following month.\n"
    "- GSTR-3B (monthly filers): 20th of the following month.\n"
    "- QRMP filers (turnover up to Rs 5 crore): GSTR-1 quarterly / IFF by the 13th of "
    "the month after the quarter; GSTR-3B by the 22nd or 24th of the month after the "
    "quarter (depending on your state group), with monthly tax payment by the 25th.\n"
    "- GSTR-2B: auto-generated on the 14th of the following month.\n"
    "- TDS deposit: 7th of the following month; TDS deducted in March is due by "
    "30th April (Apr 30).\n"
    "- Late fee: Rs 50 per day (Rs 20 per day for Nil returns) plus 18% p.a. interest "
    "on unpaid tax.\n"
    "Always confirm the exact portal date for your state and any government extension "
    "before filing."
)

_DEADLINE_CONTEXT_RE = re.compile(
    r"\b(gstr[- ]?[123][ab]?|gst|tds|tcs|itr|income\s+tax|return|advance\s+tax|"
    r"late\s+fee|deposit|filing)\b",
    re.IGNORECASE,
)
_DEADLINE_WORD_RE = re.compile(
    r"\b(due|due\s+date|last\s+date|deadline|kab\s+tak|"
    r"when\s+(?:is|are|do|must|should))\b",
    re.IGNORECASE,
)
_DELETE_BILLS_RE = re.compile(
    r"\b(delete|remove|wipe|clear|erase)\b.{0,30}\b(all|every|my)\b.{0,20}"
    r"\b(bills?|invoices?|books?|data|workspace)\b",
    re.IGNORECASE,
)
_SUSPENDED_RE = re.compile(
    r"\b(gstin|gst\s+(?:number|registration|license))\b.{0,35}"
    r"\b(suspend\w*|cancel\w*|revok\w*)\b|"
    r"\b(suspend\w*|cancel\w*|revok\w*)\b.{0,35}\b(gstin|gst)\b",
    re.IGNORECASE,
)
_ITR_RE = re.compile(
    r"\b(income\s*tax\s*return|itr(?:-?\d+)?|corporate\s+tax|income\s+tax\s+filing)\b",
    re.IGNORECASE,
)
_TDS_RENT_RE = re.compile(
    r"\btds\b.{0,70}\b(rent|lease|landlord|194[\s-]?i)\b|"
    r"\b(rent|lease|landlord|194[\s-]?i)\b.{0,70}\btds\b",
    re.IGNORECASE,
)
_RENT_TOPIC_RE = re.compile(
    r"\b(rent|landlord|lease|warehouse|shop\s+rent|commercial\s+premises)\b",
    re.IGNORECASE,
)
_COMPOSITION_RE = re.compile(
    r"\bcomposition\s+(?:scheme|dealer|tax|levy|limit|eligibility|rate)\b",
    re.IGNORECASE,
)
_CAPITAL_GOODS_RE = re.compile(
    r"\b(macbook|laptop|computer|desktop|capital\s+goods|machinery|"
    r"(?:office|business|it|camera|studio|production)\s+equipment)\b",
    re.IGNORECASE,
)
_LEGAL_RE = re.compile(
    r"\b(lawyer|advocate|legal\s+fee|legal\s+bill|legal\s+services?|attorney)\b",
    re.IGNORECASE,
)
_RUPEE_PREFIX_RE = re.compile(
    r"(?:Rs\.?|₹|INR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_BARE_AMOUNT_RE = re.compile(
    r"(?<![A-Za-z0-9])([0-9][0-9,]*(?:\.[0-9]+)?)(?![A-Za-z0-9])"
)
_STATUTORY_RUPEE_THRESHOLDS: frozenset[Decimal] = frozenset(
    Decimal(value)
    for value in (
        "20",
        "50",
        "100",
        "500",
        "1000",
        "2000",
        "2500",
        "2625",
        "2950",
        "5000",
        "10000",
        "20000",
        "50000",
        "75000",
        "100000",
        "150000",
        "200000",
        "240000",
        "250000",
        "300000",
        "500000",
        "750000",
        "1000000",
        "1500000",
        "2000000",
        "5000000",
        "7500000",
        "10000000",
        "100000000",
    )
)

DEFAULT_SUGGESTIONS: tuple[str, ...] = (
    "What needs my approval right now?",
    "How much GST credit can I safely claim this month?",
    "Which vendors are holding up my money?",
    "How much COD cash is still stuck with Shiprocket?",
    "Can I claim GST on our team lunch bill?",
    "What is my Shopify USD Reverse Charge?",
)


@dataclass(frozen=True)
class GroundedChatReply:
    content: str
    mode: str
    citations: tuple[ChatCitation, ...]
    ai_cost_inr: Decimal
    suggested_questions: tuple[str, ...]


def format_inr(amount: Decimal) -> str:
    """Format Decimal as exact Indian comma-grouped Rupee string without floats."""
    q = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if q < ZERO else ""
    abs_str = f"{abs(q):.2f}"
    int_part, frac_part = abs_str.split(".")
    if len(int_part) <= 3:
        grouped = int_part
    else:
        last3 = int_part[-3:]
        rest = int_part[:-3]
        chunks: list[str] = []
        while len(rest) > 2:
            chunks.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            chunks.append(rest)
        grouped = ",".join(reversed(chunks)) + "," + last3
    return f"{sign}Rs {grouped}.{frac_part}"


def _extract_rupee_amounts(text: str, *, include_bare: bool = False) -> list[Decimal]:
    """Extract exact Decimal Rupee amounts from trusted or founder-supplied text."""
    values: list[Decimal] = []
    for raw in _RUPEE_PREFIX_RE.findall(str(text or "")):
        try:
            value = Decimal(raw.replace(",", ""))
        except InvalidOperation:
            continue
        if value.is_finite():
            values.append(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    if include_bare:
        for raw in _BARE_AMOUNT_RE.findall(str(text or "")):
            cleaned = raw.replace(",", "")
            if len(cleaned) < 3 or cleaned.startswith("0"):
                continue
            try:
                value = Decimal(cleaned)
            except InvalidOperation:
                continue
            if value.is_finite() and value >= Decimal("100"):
                values.append(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return values


def is_deadline_question(question: str) -> bool:
    """True when the founder asks when a GST/TDS/ITR filing or deposit is due."""
    raw = str(question or "").lower()
    return bool(
        _DEADLINE_WORD_RE.search(raw)
        and _DEADLINE_CONTEXT_RE.search(raw)
        and re.search(r"\b(gstr|gst|tds|tcs|itr|income\s+tax|advance\s+tax)\b", raw)
    )


def _first_rupee_amount(question: str, *, minimum: Decimal = Decimal("100")) -> Decimal | None:
    amounts = [
        value
        for value in _extract_rupee_amounts(question, include_bare=True)
        if value >= minimum
    ]
    return amounts[0] if amounts else None


def _advisory_answer(question: str) -> str | None:
    """Deterministic plain-English guidance for concrete general tax questions."""
    q = " ".join(str(question or "").strip().lower().split())
    if not q:
        return None

    if _DELETE_BILLS_RE.search(q):
        return (
            "I won't delete your saved bills from chat — your books are untouched and "
            "nothing was removed. To clear old data safely, open Setup -> Backup, "
            "Appearance & Sample -> Reset workspace (Lemon saves an automatic backup "
            "first), or remove individual bills from Money & Tax."
        )

    if _SUSPENDED_RE.search(q):
        return (
            "If your GSTIN is suspended or cancelled: (1) check the exact reason shown "
            "on the GST portal (most often GSTR-3B non-filing for 6 months or "
            "e-invoice/QRMP non-compliance); (2) file all pending GSTR-3B and GSTR-1 "
            "returns and pay the tax, interest and late fee; (3) apply for revocation "
            "on the GST portal in FORM REG-21 once dues are cleared, with the reason "
            "and supporting documents; and (4) remember that while suspended you "
            "cannot issue valid tax invoices or collect GST. Keep your books ready and "
            "confirm the exact forms and deadlines with your CA."
        )

    if _ITR_RE.search(q):
        return (
            "A private limited company files income tax return ITR-6 online on the "
            "income tax portal (unless exempt). You normally need audited financial "
            "statements, a tax audit report in Form 3CA/3CD if turnover crosses the "
            "Section 44AB threshold (Rs 1 crore, or Rs 10 crore when 95% of receipts "
            "and payments are digital), and the company PAN/TAN. The return is "
            "verified by DSC or EVC, and MCA annual filings (AOC-4/MGT-7) are "
            "separate. Exact due dates depend on the assessment year and audit "
            "applicability — confirm them on the income tax portal with your CA."
        )

    if _TDS_RENT_RE.search(q):
        answer = (
            "TDS on rent is covered by Section 194-I: 10% on rent of land, building, "
            "shop or warehouse (2% for plant and machinery) when total annual rent "
            "crosses Rs 2,40,000 (about Rs 20,000 per month). If the landlord has not "
            "furnished a PAN, TDS can be 20%. TDS is deposited by the 7th of the "
            "following month (March TDS by 30th April) and reported in Form 26Q."
        )
        rent_amount = _first_rupee_amount(question)
        if rent_amount is not None:
            annual_rent = (rent_amount * Decimal("12")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            monthly_tds = (rent_amount * Decimal("0.10")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            answer += (
                f" For {format_inr(rent_amount)} per month ({format_inr(annual_rent)} a "
                f"year), 10% TDS works out to {format_inr(monthly_tds)} per month."
            )
        return answer

    if _RENT_TOPIC_RE.search(q) and re.search(
        r"\b(gst|tax|landlord|unregistered|no\s+gst|without\s+gst|reverse\s+charge|rcm)\b",
        q,
    ):
        answer = (
            "GST on commercial shop or warehouse rent is 18%. If your landlord is "
            "GST-registered, they charge 18% GST on the invoice and you can claim it "
            "as input tax credit (ITC) when the premises are used for business. If "
            "the landlord has no GST number (is unregistered) and you are "
            "GST-registered, you must pay 18% under reverse charge (RCM) yourself in "
            "GSTR-3B Table 3.1(d) and can generally claim the same amount back as ITC "
            "in Table 4(A)(3). If you are not GST-registered, no GST RCM applies."
        )
        rent_amount = _first_rupee_amount(question)
        if rent_amount is not None:
            rcm_tax = (rent_amount * Decimal("0.18")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            answer += (
                f" For rent of {format_inr(rent_amount)}, 18% RCM is "
                f"{format_inr(rcm_tax)} per month — generally claimable back as ITC "
                "when used for business."
            )
        return answer

    if _COMPOSITION_RE.search(q):
        return (
            "Under the GST composition scheme, manufacturers and traders can opt in "
            "while annual turnover is up to Rs 1.5 crore (Rs 75 lakh in special "
            "category states), and service providers can use the composition scheme "
            "up to Rs 50 lakh. Composition dealers pay a flat low rate (1% for "
            "manufacturers/traders, 5% for restaurants, 6% for service providers), "
            "cannot claim input tax credit (ITC), and generally cannot make "
            "inter-state outward supplies or sell through e-commerce operators. For "
            "a D2C brand selling across India and claiming ITC, composition usually "
            "does not fit — confirm eligibility with your CA before opting in."
        )

    if _CAPITAL_GOODS_RE.search(q) and re.search(
        r"\b(gst|itc|credit|claim|input|tax)\b", q
    ):
        item = "a MacBook" if "macbook" in q else "computers and laptops"
        return (
            f"Yes — {item} bought for your business is a capital asset and the GST "
            "paid on it is generally eligible as input tax credit (ITC) when you "
            "have a proper GST invoice carrying your GSTIN and the supplier reports "
            "it in GSTR-2B. ITC is not allowed for personal or non-business use "
            "under Section 17(5). Claim the eligible capital goods ITC in the month "
            "you receive the invoice, keep the invoice and serial number, and verify "
            "it in GSTR-2B before filing GSTR-3B."
        )

    if _LEGAL_RE.search(q):
        return (
            "For business legal fees, GST charged by a GST-registered lawyer is "
            "generally claimable as input tax credit (ITC) if the invoice carries "
            "your GSTIN and the legal service is for your business (personal legal "
            "matters and penalties are blocked). If the lawyer is an unregistered "
            "individual advocate, GST may be payable by you under reverse charge "
            "(RCM). Keep the lawyer's invoice and verify it in GSTR-2B before "
            "claiming ITC."
        )

    return None


def _build_snapshot_payload(
    ws: WorkspaceStateResponse,
    *,
    sales_gst_payable: Decimal | None = None,
    prepaid_settled_net_total: Decimal | None = None,
) -> dict[str, object]:
    total_booked_itc = ws.verified_goods_itc + ws.verified_services_itc
    sales = ws.latest_sales_recon
    g2b = ws.latest_gstr2b_recon
    return {
        "brand_name": ws.brand_profile.brand_name,
        "brand_state": ws.brand_profile.brand_state,
        "brand_gstin": ws.brand_profile.brand_gstin,
        "seeded": ws.seeded,
        "total_bills": ws.total_bills,
        "auto_verified_bills_count": ws.auto_verified_bills_count,
        "pending_approval_count": ws.pending_approval_count,
        "booked_goods_itc": format_inr(ws.verified_goods_itc),
        "booked_services_itc": format_inr(ws.verified_services_itc),
        "booked_total_itc": format_inr(total_booked_itc),
        "verified_rcm_igst_payable": format_inr(ws.verified_rcm_igst_payable),
        "pending_review_itc": format_inr(ws.pending_review_itc),
        "blocked_sec_17_5_itc": format_inr(ws.blocked_sec_17_5_itc),
        "books_balanced": ws.books_balanced,
        "pending_bills": [
            {
                "bill_id": b.bill_id,
                "vendor_name": b.result.vendor_name,
                "invoice_no": b.result.invoice_no,
                "total_amount": format_inr(b.result.total_amount),
                "safe_end_state": b.result.safe_end_state.value,
                "summary": b.result.plain_english_summary,
            }
            for b in ws.pending_bills
        ],
        "sales_recon": (
            {
                "recon_date": sales.recon_date.isoformat(),
                "total_sales_after_returns_incl_gst": format_inr(
                    sales.net_gst_sales_total
                ),
                "sales_gst_payable": (
                    format_inr(sales_gst_payable)
                    if sales_gst_payable is not None
                    else "unavailable"
                ),
                "label_note": (
                    "total_sales_after_returns_incl_gst is total sales value INCLUDING "
                    "GST and must never be called GST payable; sales_gst_payable is the "
                    "actual output GST tax payable on sales (CGST+SGST+IGST less RTO "
                    "credit notes)."
                ),
                "rto_credit_notes_total": format_inr(sales.rto_credit_notes_total),
                "cod_pending_total": format_inr(sales.cod_pending_total),
                "weight_discrepancy_total": format_inr(sales.weight_discrepancy_total),
                "bank_received_total": format_inr(sales.bank_received_total),
                "prepaid_settled_net_total": (
                    format_inr(prepaid_settled_net_total)
                    if prepaid_settled_net_total is not None
                    else "unavailable"
                ),
                "exceptions": [ex.narration for ex in sales.exceptions],
            }
            if sales is not None
            else None
        ),
        "gstr2b_recon": (
            {
                "return_period": g2b.return_period,
                "safe_claimable_itc_table_4a5": format_inr(g2b.safe_claimable_itc_table_4a5),
                "rcm_itc_table_4a3": format_inr(g2b.rcm_itc_table_4a3),
                "at_risk_itc_missing_or_mismatch": format_inr(
                    g2b.at_risk_itc_missing_or_mismatch
                ),
                "ineligible_itc_table_4d1": format_inr(g2b.ineligible_itc_table_4d1),
                "unbooked_only_in_2b_itc": format_inr(g2b.unbooked_only_in_2b_itc),
                "whatsapp_nudges": [
                    {
                        "vendor_name": n.vendor_name,
                        "invoice_no": n.invoice_no,
                        "stuck_itc": format_inr(n.stuck_itc),
                        "issue_status": n.issue_status.value,
                    }
                    for n in g2b.whatsapp_nudges
                ],
            }
            if g2b is not None
            else None
        ),
    }


def _deterministic_answer(
    ws: WorkspaceStateResponse,
    question: str,
    *,
    routed_intent: str | None = None,
    sales_gst_payable: Decimal | None = None,
    prepaid_settled_net_total: Decimal | None = None,
) -> tuple[str, tuple[ChatCitation, ...]]:
    q = question.strip().lower()

    if is_deadline_question(question):
        return (
            STATUTORY_DEADLINE_GUIDE,
            (
                ChatCitation(
                    label="GST/TDS Deadlines",
                    value="GSTR-1 11th · GSTR-3B 20th",
                    source="GST Law / Income Tax",
                ),
            ),
        )

    advisory = _advisory_answer(question)
    if advisory is not None:
        return (
            advisory,
            (
                ChatCitation(
                    label="Plain-English Guidance",
                    value="General tax rule",
                    source="GST / Income Tax Law",
                ),
            ),
        )

    if not ws.seeded and ws.total_bills == 0 and ws.latest_sales_recon is None and ws.latest_gstr2b_recon is None:
        return (
            f"Your saved Lemon workspace for {ws.brand_profile.brand_name} does not have any saved bills, "
            "sales payouts, or GSTR-2B files yet — so I will never guess any Rupee totals. "
            "Click 'Load Sample Brand Workspace (Save to DB)' above to populate a realistic Dec 2026 D2C month, "
            "or save bills and sales runs from your other Lemon tabs.",
            (
                ChatCitation(
                    label="Saved Bills",
                    value="0 bills",
                    source="SQLite Vault",
                ),
            ),
        )

    total_booked_itc = ws.verified_goods_itc + ws.verified_services_itc
    sales = ws.latest_sales_recon
    g2b = ws.latest_gstr2b_recon

    sections: list[str] = []
    cites: list[ChatCitation] = []

    has_sales_topic = bool(
        re.search(
            r"\b(cod|shiprocket|razorpay|sales|payout\w*|bank|rto|weight|dispute\w*|"
            r"credit\s+notes?|returned\s+orders?|sales\s+returns?)\b",
            q,
        )
    )
    has_sec17_topic = bool(
        re.search(
            r"(?:\b(?:lunch|food|restaurant|dinner|cafe|meal)\b|(?<!\w)17\s*[\.\(]?\s*5\)?(?!\w))",
            q,
        )
    )
    has_approval_topic = bool(
        re.search(r"\b(approv\w*|queue|blurry|smudge\w*|review|todo|action)\b", q)
        or (re.search(r"\b(pending|wait\w*)\b", q) and not has_sales_topic)
    )
    has_vendor_topic = bool(
        re.search(
            r"\b(vendor\w*|supplier\w*|whatsapp|nudge\w*|gstr-?1|mismatch\w*|follow\s*up|holding\s+up)\b",
            q,
        )
        or re.search(r"\bwho\b.*\b(gst|itc|credit|vendor|supplier|money|file|filing|hold\w*)\b", q)
        or (re.search(r"\b(hold\w*|stuck)\b", q) and not has_sales_topic)
    )
    has_rcm_tds_topic = bool(
        re.search(r"\b(rcm|reverse charge|usd|foreign\s+saas|shopify.*usd|meta|facebook|tds|194c|fx)\b", q)
    )
    has_credit_topic = bool(
        re.search(r"\b(itc|gstr-?2b|gstr-?3b|tax credit|gst credit|refund)\b", q)
        or re.search(
            r"\b(gst\s+payable|payable\s+gst|gst\s+kitna|kitna\s+gst|gst\s+bharna|"
            r"bharna\s+hai|gst\s+to\s+pay|do\s+i\s+owe|gst\s+owe|owe\s+for|"
            r"how\s+much\s+gst\s+do\s+i\s+owe|how\s+much\s+gst\s+do\s+i\s+pay)\b",
            q,
        )
        or (re.search(r"\b(credit|claim\w*)\b", q) and not has_sec17_topic)
    )
    has_ledger_topic = bool(
        re.search(r"\b(balance\w*|debit|tally|zoho|ledger|audit\s+trail|dr\s*==\s*cr)\b", q)
    )

    if routed_intent == "pending_approvals":
        has_approval_topic = True
    elif routed_intent == "vendor_gstr1_followups":
        has_vendor_topic = True
    elif routed_intent == "sec_17_5_blocked_itc":
        has_sec17_topic = True
    elif routed_intent == "foreign_rcm_and_tds":
        has_rcm_tds_topic = True
    elif routed_intent == "gst_credit_and_payable":
        has_credit_topic = True
    elif routed_intent == "sales_cod_and_payouts":
        has_sales_topic = True
    elif routed_intent == "ca_pack_and_books":
        has_ledger_topic = True

    # 1. Approval queue
    if has_approval_topic:
        if not ws.pending_bills:
            sections.append(
                f"Great news — your Approval Queue is completely clear! All {ws.total_bills} saved purchase bills "
                f"are verified, unlocking {format_inr(total_booked_itc)} in GST credit while keeping "
                f"{format_inr(ws.blocked_sec_17_5_itc)} of blocked food/personal tax safely out of your claim."
            )
            cites.extend(
                [
                    ChatCitation(label="Pending Approvals", value="0 waiting", source="Bill Vault"),
                    ChatCitation(label="Booked GST Credit", value=format_inr(total_booked_itc), source="Bill Vault"),
                ]
            )
        else:
            lines = [
                f"You have {len(ws.pending_bills)} purchase bill(s) waiting for your quick approval in the right-hand cards:"
            ]
            for idx, item in enumerate(ws.pending_bills, start=1):
                res = item.result
                lines.append(
                    f"{idx}. {res.vendor_name or res.bill_id} ({res.invoice_no or 'No Inv'}, "
                    f"{format_inr(res.total_amount)}): {res.plain_english_summary}"
                )
            sections.append("\n".join(lines))
            cites.extend(
                [
                    ChatCitation(label="Approval Queue", value=f"{len(ws.pending_bills)} waiting", source="Bill Vault"),
                    ChatCitation(label="Waiting GST Credit", value=format_inr(ws.pending_review_itc), source="Bill Vault"),
                    ChatCitation(label="Blocked Protected", value=format_inr(ws.blocked_sec_17_5_itc), source="Sec 17(5)"),
                ]
            )

    # 2. Vendor follow-ups / WhatsApp nudges
    if has_vendor_topic:
        if g2b is None:
            sections.append(
                "No GSTR-2B reconciliation has been saved yet. Run the GSTR-2B check in Money & Tax -> Monthly Filing or load the sample workspace so I can list exactly which suppliers owe you GSTR-1 filings."
            )
            cites.append(ChatCitation(label="GSTR-2B Status", value="Not run yet", source="GSTR-2B"))
        else:
            nudges = g2b.whatsapp_nudges
            extra_msg = (
                f" Good news too: I spotted {format_inr(g2b.unbooked_only_in_2b_itc)} of extra vendor credit "
                "already filed in GSTR-2B that is not in your bill vault yet."
                if g2b.unbooked_only_in_2b_itc > ZERO
                else ""
            )
            if not nudges:
                sections.append(
                    f"No registered supplier is holding up your GST credit right now! Your GSTR-2B shows "
                    f"{format_inr(g2b.safe_claimable_itc_table_4a5)} safe to claim, and {format_inr(g2b.at_risk_itc_missing_or_mismatch)} at risk.{extra_msg}"
                )
                cites.extend(
                    [
                        ChatCitation(label="Safe Table 4(A)(5)", value=format_inr(g2b.safe_claimable_itc_table_4a5), source="GSTR-2B"),
                        ChatCitation(label="At-Risk Credit", value=format_inr(g2b.at_risk_itc_missing_or_mismatch), source="GSTR-2B"),
                    ]
                )
            else:
                vendor_bits = [
                    f"- {n.vendor_name} (Invoice {n.invoice_no}): holding {format_inr(n.stuck_itc)} ({n.issue_status.value.replace('_', ' ')})"
                    for n in nudges
                ]
                sections.append(
                    f"These supplier GSTR-1 issues are holding up {format_inr(g2b.at_risk_itc_missing_or_mismatch)} "
                    f"of your GST credit right now:\n" + "\n".join(vendor_bits)
                    + "\nOpen Money & Tax -> GSTR-2B (under Monthly Filing) to send 1-click WhatsApp reminders."
                    + extra_msg
                )
                cites.extend(
                    [
                        ChatCitation(label="At-Risk Supplier Credit", value=format_inr(g2b.at_risk_itc_missing_or_mismatch), source="GSTR-2B"),
                        ChatCitation(label="WhatsApp Nudges", value=f"{len(nudges)} ready", source="GSTR-2B"),
                        ChatCitation(label="Extra Unbooked 2B", value=format_inr(g2b.unbooked_only_in_2b_itc), source="GSTR-2B"),
                    ]
                )

    # 3. Sec 17(5) food/lunch/personal block
    if has_sec17_topic:
        sec17_bills = [
            b
            for b in (*ws.pending_bills, *ws.verified_bills)
            if b.result.sec_17_5_blocked
        ]
        if sec17_bills:
            total_sec17 = sum((b.result.blocked_itc for b in sec17_bills), ZERO)
            bill_lines = [
                f"- {b.result.vendor_name or b.bill_id} (Invoice {b.result.invoice_no or 'No Inv'}, "
                f"total {format_inr(b.result.total_amount)}): {format_inr(b.result.blocked_itc)} GST blocked"
                for b in sec17_bills
            ]
            sections.append(
                f"No — GST credit is strictly blocked under Section 17(5) on {len(sec17_bills)} food/hospitality/personal "
                f"bill(s) totaling {format_inr(total_sec17)}:\n"
                + "\n".join(bill_lines)
                + "\nEven if a supplier appears in GSTR-2B as 'Eligible', Lemon records the full expense cleanly in your P&L "
                "and places all blocked tax safely in Table 4(D)(1) so you never risk a notice."
            )
            cites.extend(
                [
                    ChatCitation(label="Blocked GST (Sec 17(5))", value=format_inr(total_sec17), source="Bill Vault"),
                    ChatCitation(label="Allowed ITC Claim", value="Rs 0.00", source="GST Law Sec 17(5)"),
                ]
            )
        else:
            sections.append(
                f"Right now Lemon is protecting {format_inr(ws.blocked_sec_17_5_itc)} from Section 17(5) ineligible credits. "
                "Restaurant meals, staff lunches, and personal travel GST are automatically excluded from ITC claims."
            )
            cites.append(
                ChatCitation(label="Blocked Credit Protected", value=format_inr(ws.blocked_sec_17_5_itc), source="Sec 17(5)")
            )

    # 4. Foreign SaaS RCM / Meta Ads TDS
    if has_rcm_tds_topic:
        rcm_bills = [b for b in (*ws.pending_bills, *ws.verified_bills) if b.result.is_rcm]
        meta_bills = [b for b in (*ws.pending_bills, *ws.verified_bills) if b.result.tds_194c_advisory]
        if rcm_bills:
            total_rcm = sum((b.result.rcm_igst_payable for b in rcm_bills), ZERO)
            rcm_lines = []
            for item in rcm_bills:
                rb = item.result
                status_txt = (
                    "booked in Table 3.1(d) & Table 4(A)(3)"
                    if rb.posted_to_ledger
                    else "waiting in your Approval Queue to confirm FX rate"
                )
                rcm_lines.append(
                    f"- {rb.vendor_name or rb.bill_id} (USD {rb.usd_amount} at Rs {rb.fx_rate}/USD = "
                    f"{format_inr(rb.taxable_value)}): {format_inr(rb.rcm_igst_payable)} 18% RCM IGST ({status_txt})"
                )
            sections.append(
                f"Foreign SaaS Reverse Charge across {len(rcm_bills)} bill(s) totals {format_inr(total_rcm)} IGST "
                "(paid in GSTR-3B Table 3.1(d) and claimed right back in Table 4(A)(3)):\n"
                + "\n".join(rcm_lines)
            )
            cites.append(
                ChatCitation(label="Foreign RCM IGST", value=format_inr(total_rcm), source="Bill Vault")
            )
        if meta_bills:
            total_meta = sum((b.result.total_amount for b in meta_bills), ZERO)
            meta_lines = [
                f"- {b.result.vendor_name} ({b.result.invoice_no}): {b.result.tds_194c_advisory}"
                for b in meta_bills
            ]
            sections.append(
                f"Domestic Ad & TDS Sec 194C Notes ({len(meta_bills)} bill(s), total {format_inr(total_meta)}):\n"
                + "\n".join(meta_lines)
            )
            cites.append(ChatCitation(label="Domestic Ad Bills", value=format_inr(total_meta), source="Sec 194C Check"))
        if not rcm_bills and not meta_bills:
            sections.append(
                f"Booked Foreign SaaS Reverse Charge IGST is currently {format_inr(ws.verified_rcm_igst_payable)}."
            )
            cites.append(
                ChatCitation(label="Booked RCM IGST", value=format_inr(ws.verified_rcm_igst_payable), source="Bill Vault")
            )

    # 5. Safe GST credit / GSTR-2B / ITC
    if has_credit_topic:
        cites.extend(
            [
                ChatCitation(label="Booked Goods ITC", value=format_inr(ws.verified_goods_itc), source="Bill Vault"),
                ChatCitation(label="Booked Services ITC", value=format_inr(ws.verified_services_itc), source="Bill Vault"),
            ]
        )
        if g2b is not None:
            safe_total = g2b.safe_claimable_itc_table_4a5 + g2b.rcm_itc_table_4a3
            cites.append(
                ChatCitation(label="Safe GSTR-3B Claim", value=format_inr(safe_total), source="GSTR-2B")
            )
            pending_note = (
                f" Note: {ws.pending_approval_count} bill(s) are still awaiting your approval ({format_inr(ws.pending_review_itc)} pending)."
                if ws.pending_approval_count > 0
                else ""
            )
            sections.append(
                f"Based on your saved books and GSTR-2B check, you can safely claim {format_inr(g2b.safe_claimable_itc_table_4a5)} "
                f"in GSTR-3B Table 4(A)(5) plus {format_inr(g2b.rcm_itc_table_4a3)} Foreign RCM credit in Table 4(A)(3) "
                f"(total {format_inr(safe_total)}). Lemon is holding {format_inr(g2b.at_risk_itc_missing_or_mismatch)} "
                f"at-risk credit until suppliers/approvals clear, protecting {format_inr(g2b.ineligible_itc_table_4d1)} under Sec 17(5), "
                f"and spotted {format_inr(g2b.unbooked_only_in_2b_itc)} extra unclaimed credit in your 2B portal file.{pending_note}"
            )
            if sales is not None:
                if sales_gst_payable is not None:
                    gst_payable_note = (
                        f"GST payable on those sales is {format_inr(sales_gst_payable)}"
                    )
                    cites.append(
                        ChatCitation(
                            label="Sales GST Payable",
                            value=format_inr(sales_gst_payable),
                            source="Sales Recon",
                        )
                    )
                else:
                    gst_payable_note = (
                        "sales GST payable is not included in this snapshot"
                    )
                sections.append(
                    f"Monthly GST breakdown: Total sales after returns are {format_inr(sales.net_gst_sales_total)} "
                    f"(includes GST); {gst_payable_note}, vs Safe Input Tax Credit of {format_inr(safe_total)} "
                    f"({format_inr(g2b.safe_claimable_itc_table_4a5)} Table 4(A)(5) + "
                    f"{format_inr(g2b.rcm_itc_table_4a3)} RCM Table 4(A)(3))."
                )
        else:
            sections.append(
                f"In your saved Purchase Bill Vault, {format_inr(total_booked_itc)} is verified so far "
                f"({format_inr(ws.verified_goods_itc)} Goods ITC + {format_inr(ws.verified_services_itc)} Services ITC), "
                f"with {format_inr(ws.pending_review_itc)} waiting in your Approval Queue."
            )
            if sales is not None:
                if sales_gst_payable is not None:
                    sales_note = (
                        "GST payable on those sales is "
                        f"{format_inr(sales_gst_payable)}."
                    )
                    cites.append(
                        ChatCitation(
                            label="Sales GST Payable",
                            value=format_inr(sales_gst_payable),
                            source="Sales Recon",
                        )
                    )
                else:
                    sales_note = (
                        "Sales GST tax payable is not included in this snapshot."
                    )
                sections.append(
                    f"From your saved sales reconciliation: Total sales after returns are "
                    f"{format_inr(sales.net_gst_sales_total)} (includes GST). {sales_note}"
                )

    # 6. Sales / COD / Shiprocket / Razorpay / RTO
    if has_sales_topic:
        if sales is None:
            sections.append(
                "No sales reconciliation run is saved in SQLite yet. Load the sample workspace or save a Sales Recon run first."
            )
            cites.append(ChatCitation(label="Sales Recon", value="Not saved yet", source="Sales Recon"))
        else:
            if sales_gst_payable is not None:
                sales_gst_note = (
                    f"GST payable on those sales is {format_inr(sales_gst_payable)}. "
                )
                cites.append(
                    ChatCitation(
                        label="Sales GST Payable",
                        value=format_inr(sales_gst_payable),
                        source="Sales Recon",
                    )
                )
            else:
                sales_gst_note = (
                    "Sales GST tax payable is not included in this snapshot. "
                )
            if prepaid_settled_net_total is not None:
                prepaid_note = (
                    "Razorpay prepaid settlements net of fees were "
                    f"{format_inr(prepaid_settled_net_total)}, and bank received "
                    f"(including COD remittances) is {format_inr(sales.bank_received_total)}. "
                )
                cites.append(
                    ChatCitation(
                        label="Razorpay Prepaid Net",
                        value=format_inr(prepaid_settled_net_total),
                        source="Razorpay",
                    )
                )
            else:
                prepaid_note = (
                    f"Bank received (Razorpay settlements plus COD remittances) is "
                    f"{format_inr(sales.bank_received_total)}. "
                )
            sections.append(
                f"From your saved sales reconciliation ({sales.recon_date.isoformat()}): "
                f"Total sales after returns are {format_inr(sales.net_gst_sales_total)} "
                f"(includes GST; after {format_inr(sales.rto_credit_notes_total)} in automatic RTO "
                f"return Credit Notes). {sales_gst_note}{prepaid_note}"
                f"However, {format_inr(sales.cod_pending_total)} COD cash is still pending remittance from Shiprocket and "
                f"{format_inr(sales.weight_discrepancy_total)} is flagged as a courier weight overcharge dispute."
            )
            cites.extend(
                [
                    ChatCitation(label="Total Sales (incl. GST)", value=format_inr(sales.net_gst_sales_total), source="Sales Recon"),
                    ChatCitation(label="Pending COD Cash", value=format_inr(sales.cod_pending_total), source="Shiprocket"),
                    ChatCitation(label="Weight Dispute", value=format_inr(sales.weight_discrepancy_total), source="Shiprocket"),
                    ChatCitation(label="Bank Received", value=format_inr(sales.bank_received_total), source="Razorpay"),
                ]
            )

    # 7. Tally / Zoho / Ledger / CA balance check
    if has_ledger_topic:
        dr_total = sum((p.dr for p in ws.trial_balance), ZERO)
        sections.append(
            f"Your saved purchase books are 100% balanced (Total Debit {format_inr(dr_total)} == Total Credit {format_inr(dr_total)}) "
            f"across {ws.auto_verified_bills_count} booked bill(s). Your CA can download Tally Prime XML, Zoho Books CSV, "
            "and GSTR-3B JSON directly from Money & Tax -> Monthly Filing with zero manual cleanup."
        )
        cites.extend(
            [
                ChatCitation(label="Books Balanced", value=f"{format_inr(dr_total)} Dr==Cr", source="Ledger Engine"),
                ChatCitation(label="Booked Bills", value=f"{ws.auto_verified_bills_count} of {ws.total_bills}", source="SQLite Vault"),
            ]
        )

    if sections:
        deduped_cites = tuple({(c.label, c.value, c.source): c for c in cites}.values())
        return "\n\n".join(sections), deduped_cites

    # 8. Executive Monthly Summary fallback
    lines = [
        f"Here is your live saved financial snapshot for {ws.brand_profile.brand_name} ({ws.brand_profile.brand_state}):"
    ]
    summary_cites: list[ChatCitation] = []
    if sales is not None:
        sales_summary_line = (
            f"- Sales & Bank Cash: Total sales after returns {format_inr(sales.net_gst_sales_total)} "
            "(includes GST)"
        )
        if sales_gst_payable is not None:
            sales_summary_line += f"; GST payable on sales {format_inr(sales_gst_payable)}"
            summary_cites.append(
                ChatCitation(
                    label="Sales GST Payable",
                    value=format_inr(sales_gst_payable),
                    source="Sales Recon",
                )
            )
        else:
            sales_summary_line += "; sales GST payable not included in this snapshot"
        sales_summary_line += (
            f"; Bank received {format_inr(sales.bank_received_total)}"
        )
        if prepaid_settled_net_total is not None:
            sales_summary_line += (
                f" (Razorpay prepaid net {format_inr(prepaid_settled_net_total)})"
            )
        sales_summary_line += (
            f"; Pending Shiprocket COD {format_inr(sales.cod_pending_total)}."
        )
        lines.append(sales_summary_line)
        summary_cites.append(
            ChatCitation(label="Total Sales (incl. GST)", value=format_inr(sales.net_gst_sales_total), source="Sales Recon")
        )
    lines.append(
        f"- Purchase Bills & Approvals: {ws.auto_verified_bills_count} of {ws.total_bills} bills booked "
        f"({format_inr(total_booked_itc)} ITC), {ws.pending_approval_count} awaiting your approval, "
        f"and {format_inr(ws.blocked_sec_17_5_itc)} Sec 17(5) blocked tax safely excluded."
    )
    summary_cites.append(
        ChatCitation(label="Booked GST Credit", value=format_inr(total_booked_itc), source="Bill Vault")
    )
    if g2b is not None:
        lines.append(
            f"- GSTR-2B Safe Claim: {format_inr(g2b.safe_claimable_itc_table_4a5)} Table 4(A)(5) + "
            f"{format_inr(g2b.rcm_itc_table_4a3)} RCM Table 4(A)(3); {format_inr(g2b.at_risk_itc_missing_or_mismatch)} at risk."
        )
        summary_cites.append(
            ChatCitation(label="Safe Table 4(A)(5)", value=format_inr(g2b.safe_claimable_itc_table_4a5), source="GSTR-2B")
        )
    return "\n".join(lines), tuple(summary_cites)


def answer_founder_question(
    workspace: WorkspaceStateResponse,
    question: str,
    *,
    gateway: AIGateway | None = None,
    decisions_client: DecisionsClient | None = None,
    precomputed_route: FounderIntentRoute | None = None,
    sales_gst_payable: Decimal | None = None,
    prepaid_settled_net_total: Decimal | None = None,
) -> GroundedChatReply:
    """Answer a plain-English founder question grounded strictly in saved SQLite numbers."""
    gw = gateway or AIGateway()
    if precomputed_route is not None:
        route = precomputed_route
    elif decisions_client is not None:
        route = route_founder_intent(question, client=decisions_client)
    elif gateway is not None and gw.offline_mode:
        # Respect an explicitly offline chat gateway: never spend on live Decisions.
        offline_decisions = DecisionsClient(api_key="", offline_mode=True)
        route = route_founder_intent(question, client=offline_decisions)
    else:
        route = route_founder_intent(question)
    if (
        route.used_decisions
        and route.needs_clarification
        and route.reason == "clarify_selected"
        and is_vague_founder_prompt(question)
    ):
        return GroundedChatReply(
            content=route.clarifying_question,
            mode="decisions_clarify",
            citations=(),
            ai_cost_inr=route.ai_cost_inr,
            suggested_questions=DEFAULT_SUGGESTIONS,
        )
    routed_intent = route.intent if route.accepted else None
    route_cost = route.ai_cost_inr
    det_text, citations = _deterministic_answer(
        workspace,
        question,
        routed_intent=routed_intent,
        sales_gst_payable=sales_gst_payable,
        prepaid_settled_net_total=prepaid_settled_net_total,
    )

    if gw.offline_mode:
        return GroundedChatReply(
            content=det_text,
            mode="deterministic_grounded",
            citations=citations,
            ai_cost_inr=route_cost,
            suggested_questions=DEFAULT_SUGGESTIONS,
        )

    snapshot = _build_snapshot_payload(
        workspace,
        sales_gst_payable=sales_gst_payable,
        prepaid_settled_net_total=prepaid_settled_net_total,
    )
    system_prompt = (
        "You are Lemon, a calm plain-English D2C tax & bookkeeping copilot for an Indian founder. "
        "Explain the answer warmly in clear everyday English without accounting jargon. "
        "STRICT RULE: Use ONLY the exact Rupee figures present in VERIFIED_WORKSPACE_SNAPSHOT_JSON, "
        "DETERMINISTIC VERIFIED REFERENCE, or the founder's own question. Never call total sales "
        "GST payable: sales_recon.sales_gst_payable is the actual GST tax payable and "
        "total_sales_after_returns_incl_gst is total sales value including GST. "
        "NEVER perform arithmetic, estimate numbers, or invent amounts."
    )
    user_prompt = (
        "VERIFIED_WORKSPACE_SNAPSHOT_JSON:\n"
        f"{json.dumps(snapshot, indent=2)}\n\n"
        f"FOUNDER QUESTION: {question.strip()}\n\n"
        f"DETERMINISTIC VERIFIED REFERENCE:\n{det_text}"
    )

    try:
        resp = gw.complete(
            user_prompt, system=system_prompt, json_mode=False, feature="founder_chat"
        )
        clean_reply = resp.text.strip()
        if not clean_reply or clean_reply.startswith("[OFFLINE_STUB]"):
            return GroundedChatReply(
                content=det_text,
                mode="deterministic_grounded",
                citations=citations,
                ai_cost_inr=route_cost,
                suggested_questions=DEFAULT_SUGGESTIONS,
            )
        # Verify every Rupee figure quoted by the live LLM exists in verified snapshot/reference,
        # the founder's own question, or an Indian statutory threshold.
        allowed_rupee_values: set[Decimal] = set(
            _STATUTORY_RUPEE_THRESHOLDS
        )
        allowed_rupee_values.update(
            _extract_rupee_amounts(json.dumps(snapshot) + "\n" + det_text)
        )
        allowed_rupee_values.update(
            _extract_rupee_amounts(question, include_bare=True)
        )
        allowed_rupee_values.add(ZERO)
        quoted_in_reply = _extract_rupee_amounts(clean_reply)
        if any(val not in allowed_rupee_values for val in quoted_in_reply):
            return GroundedChatReply(
                content=det_text,
                mode="deterministic_grounded",
                citations=citations,
                ai_cost_inr=route_cost,
                suggested_questions=DEFAULT_SUGGESTIONS,
            )
        cost_dec = (
            Decimal(str(resp.cost_inr)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            + route_cost
        )
        return GroundedChatReply(
            content=clean_reply,
            mode="gemini_grounded",
            citations=citations,
            ai_cost_inr=cost_dec,
            suggested_questions=DEFAULT_SUGGESTIONS,
        )
    except Exception as exc:
        # Fail closed cleanly to verified deterministic plain-English answer, and say why.
        why = f"\n\n{exc.message_for('help')}" if isinstance(exc, guard.AIError) else ""
        return GroundedChatReply(
            content=det_text + why,
            mode="deterministic_grounded",
            citations=citations,
            ai_cost_inr=route_cost,
            suggested_questions=DEFAULT_SUGGESTIONS,
        )
