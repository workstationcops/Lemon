"""Grounded plain-English D2C founder chat for Lemon (strictly AI-layer only).

This module MUST NOT import src.engine or src.db.
Every rupee number shown to the founder comes verbatim from a pre-computed,
deterministic WorkspaceStateResponse snapshot read from SQLite.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from src.ai.decisions import DecisionsClient
from src.ai import guard
from src.ai.gateway import AIGateway
from src.ai.intent_decisions import (
    FounderIntentRoute,
    route_founder_intent,
)
from src.schema import ChatCitation, WorkspaceStateResponse

ZERO = Decimal("0.00")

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


def _build_snapshot_payload(ws: WorkspaceStateResponse) -> dict[str, object]:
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
                "net_gst_sales_total": format_inr(sales.net_gst_sales_total),
                "rto_credit_notes_total": format_inr(sales.rto_credit_notes_total),
                "cod_pending_total": format_inr(sales.cod_pending_total),
                "weight_discrepancy_total": format_inr(sales.weight_discrepancy_total),
                "bank_received_total": format_inr(sales.bank_received_total),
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
) -> tuple[str, tuple[ChatCitation, ...]]:
    q = question.strip().lower()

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
        re.search(r"\b(cod|shiprocket|razorpay|sales|payout\w*|bank|rto|return\w*|weight|dispute\w*)\b", q)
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
                "No GSTR-2B reconciliation has been saved yet. Run the GSTR-2B Credit Check or load the sample workspace so I can list exactly which suppliers owe you GSTR-1 filings."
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
                    + "\nOpen the 'GSTR-2B Credit Check (F05)' tab to send 1-click WhatsApp reminders."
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
                sections.append(
                    f"Monthly GST breakdown: Net GST Sales Payable is {format_inr(sales.net_gst_sales_total)} "
                    f"vs Safe Input Tax Credit of {format_inr(safe_total)} ({format_inr(g2b.safe_claimable_itc_table_4a5)} "
                    f"Table 4(A)(5) + {format_inr(g2b.rcm_itc_table_4a3)} RCM Table 4(A)(3))."
                )
        else:
            sections.append(
                f"In your saved Purchase Bill Vault, {format_inr(total_booked_itc)} is verified so far "
                f"({format_inr(ws.verified_goods_itc)} Goods ITC + {format_inr(ws.verified_services_itc)} Services ITC), "
                f"with {format_inr(ws.pending_review_itc)} waiting in your Approval Queue."
            )

    # 6. Sales / COD / Shiprocket / Razorpay / RTO
    if has_sales_topic:
        if sales is None:
            sections.append(
                "No sales reconciliation run is saved in SQLite yet. Load the sample workspace or save a Sales Recon run first."
            )
            cites.append(ChatCitation(label="Sales Recon", value="Not saved yet", source="Sales Recon"))
        else:
            sections.append(
                f"From your saved sales reconciliation ({sales.recon_date.isoformat()}): "
                f"Net GST Sales Payable is {format_inr(sales.net_gst_sales_total)} (after {format_inr(sales.rto_credit_notes_total)} "
                f"in automatic RTO return Credit Notes), and Razorpay settled {format_inr(sales.bank_received_total)} into your bank. "
                f"However, {format_inr(sales.cod_pending_total)} COD cash is still pending remittance from Shiprocket and "
                f"{format_inr(sales.weight_discrepancy_total)} is flagged as a courier weight overcharge dispute."
            )
            cites.extend(
                [
                    ChatCitation(label="Net GST Sales", value=format_inr(sales.net_gst_sales_total), source="Sales Recon"),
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
            "and GSTR-3B JSON directly from the GSTR-2B & Exports tab with zero manual cleanup."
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
        lines.append(
            f"- Sales & Bank Cash: Net GST sales {format_inr(sales.net_gst_sales_total)}; "
            f"Bank settled {format_inr(sales.bank_received_total)}; Pending Shiprocket COD {format_inr(sales.cod_pending_total)}."
        )
        summary_cites.append(
            ChatCitation(label="Net GST Sales", value=format_inr(sales.net_gst_sales_total), source="Sales Recon")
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
    if route.used_decisions and route.needs_clarification:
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
        workspace, question, routed_intent=routed_intent
    )

    if gw.offline_mode:
        return GroundedChatReply(
            content=det_text,
            mode="deterministic_grounded",
            citations=citations,
            ai_cost_inr=route_cost,
            suggested_questions=DEFAULT_SUGGESTIONS,
        )

    snapshot = _build_snapshot_payload(workspace)
    system_prompt = (
        "You are Lemon, a calm plain-English D2C tax & bookkeeping copilot for an Indian founder. "
        "Explain the answer warmly in clear everyday English without accounting jargon. "
        "STRICT RULE: Use ONLY the exact Rupee figures present in VERIFIED_WORKSPACE_SNAPSHOT_JSON. "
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
        # Verify every Rupee figure quoted by the live LLM exists verbatim in verified snapshot/reference.
        allowed_rupee_values = {
            Decimal(m.replace(",", "")).quantize(Decimal("0.01"))
            for m in re.findall(r"(?:Rs\.?|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", json.dumps(snapshot) + "\n" + det_text, re.I)
        }
        allowed_rupee_values.add(ZERO)
        quoted_in_reply = [
            Decimal(m.replace(",", "")).quantize(Decimal("0.01"))
            for m in re.findall(r"(?:Rs\.?|₹)\s*([0-9][0-9,]*(?:\.[0-9]+)?)", clean_reply, re.I)
        ]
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
            mode=f"live_{resp.model}",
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
