"""Domain FastAPI router: browser endpoints."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse


from src.ai.browser_copilot import (
    answer_portal_step_question,
    get_runtime_capabilities,
    is_safe_action_target,
)
from src.ai.intent_decisions import check_browser_safety
from src.engine.browser_playbooks import (
    advance_portal_session,
    build_portal_session_plan,
    list_portal_playbooks,
    validate_public_web_url,
)
from src.schema import (
    BrowserActionRequest,
    BrowserActionResponse,
    BrowserHelperAskRequest,
    BrowserNavigateRequest,
    BrowserPageSnapshot,
    BrowserPortalType,
    BrowserSessionStartRequest,
    BrowserStepAdvanceRequest,
    BrowserStepKind,
    SafeEndState,
)



from src.api.deps import (
    get_workspace_store,
    get_browser_runtime,
    _safe_response,
)

router = APIRouter()


@router.get("/api/v1/browser/playbooks")
def browser_playbooks_endpoint() -> dict[str, Any]:
    """Return supported gov.in portal playbooks, live Playwright runtime status, and recent sessions."""
    playbooks = [p.model_dump(mode="json") for p in list_portal_playbooks()]
    runtime = get_runtime_capabilities().model_dump(mode="json")
    recent = [s.model_dump(mode="json") for s in get_workspace_store().list_browser_sessions(limit=10)]
    return {
        "playbooks": playbooks,
        "runtime": runtime,
        "recent_sessions": recent,
    }


@router.get("/api/v1/browser/sessions")
def browser_sessions_list_endpoint() -> dict[str, Any]:
    """List saved Guided Browser Co-Pilot sessions."""
    sessions = get_workspace_store().list_browser_sessions(limit=15)
    return {
        "count": len(sessions),
        "sessions": [s.model_dump(mode="json") for s in sessions],
    }


@router.post("/api/v1/browser/sessions/start")
def browser_session_start_endpoint(payload: BrowserSessionStartRequest) -> JSONResponse:
    """Run deterministic gov.in pre-flight checks and optionally open a visible live browser window."""
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    session_id = f"BRW-{uuid.uuid4().hex[:10].upper()}"
    state = build_portal_session_plan(payload, session_id=session_id, now_iso=now_iso)

    if state.session_status != "preflight_blocked" and payload.live_browser:
        runtime = get_browser_runtime()
        allow_any = payload.portal_type == BrowserPortalType.CUSTOM_WEBSITE
        try:
            ok, msg = runtime.start_live_session(
                session_id, state.portal_url, allow_any_public_https=allow_any
            )
        except TypeError:
            ok, msg = runtime.start_live_session(session_id, state.portal_url)
        if ok:
            reader = getattr(runtime, "read_page_snapshot", None)
            snap = reader(session_id) if callable(reader) else None
            state = state.model_copy(
                update={
                    "mode": "live_browser",
                    "live_browser_active": True,
                    "last_page_snapshot": snap,
                    "plain_english_summary": (
                        f"Opened visible browser window on {state.portal_title}. "
                        f"First active step: {state.steps[state.current_step_index].title}"
                    ),
                }
            )
        else:
            state = state.model_copy(
                update={
                    "mode": "guided_preview",
                    "live_browser_active": False,
                    "preflight_warnings": (*state.preflight_warnings, msg),
                    "plain_english_summary": (
                        f"Could not open live browser window ({msg}). Continuing cleanly in Guided Preview mode."
                    ),
                }
            )

    saved = get_workspace_store().save_browser_session(
        state, action="session_started", actor="founder"
    )
    return _safe_response(saved)


@router.post("/api/v1/browser/sessions/{session_id}/advance")
def browser_session_advance_endpoint(
    session_id: str, payload: BrowserStepAdvanceRequest
) -> JSONResponse:
    """Apply safe prefill fields (if live & ready) and advance one step, enforcing Human Gates."""
    store = get_workspace_store()
    current_state = store.get_browser_session(session_id)
    if current_state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    applied_keys: set[str] = set()
    prefill_note = ""
    if (
        not payload.auto_bypass_human_gate
        and current_state.session_status == "ready_to_prefill"
        and current_state.live_browser_active
        and 0 <= current_state.current_step_index < len(current_state.steps)
    ):
        active_step = current_state.steps[current_state.current_step_index]
        if active_step.kind == BrowserStepKind.AUTO_PREFILL and active_step.fields_to_fill:
            applied_keys, prefill_note = get_browser_runtime().prefill_step_fields(
                session_id, active_step.fields_to_fill
            )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    updated = advance_portal_session(
        current_state,
        payload,
        prefill_applied_keys=applied_keys,
        prefill_note=prefill_note,
        now_iso=now_iso,
    )
    saved = store.save_browser_session(updated, action="step_advanced", actor="founder")
    return _safe_response(saved)


@router.post("/api/v1/browser/sessions/{session_id}/ask-helper")
def browser_session_ask_helper_endpoint(
    session_id: str, payload: BrowserHelperAskRequest
) -> JSONResponse:
    """Answer founder questions about the current portal step while refusing bypass attempts."""
    state = get_workspace_store().get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})
    resp = answer_portal_step_question(state, payload.question)
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@router.post("/api/v1/browser/sessions/{session_id}/close")
def browser_session_close_endpoint(session_id: str) -> JSONResponse:
    """Close any open visible browser window and mark the session closed in SQLite."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})
    get_browser_runtime().close_session(session_id)
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    closed_state = state.model_copy(
        update={
            "live_browser_active": False,
            "session_status": "closed",
            "waiting_for_human_gate": False,
            "plain_english_summary": "Closed the browser co-pilot session cleanly.",
            "updated_at": now_iso,
        }
    )
    saved = store.save_browser_session(closed_state, action="session_closed", actor="founder")
    return JSONResponse(status_code=200, content=saved.model_dump(mode="json"))


@router.post("/api/v1/browser/sessions/{session_id}/navigate")
def browser_session_navigate_endpoint(
    session_id: str, payload: BrowserNavigateRequest
) -> JSONResponse:
    """Navigate the browser session to any safe public https:// URL."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    try:
        safe_url = validate_public_web_url(payload.url)
    except ValueError as exc:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type="navigate",
                executed=False,
                plain_english_message=str(exc),
            )
        )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if state.live_browser_active:
        ok, snap, msg = get_browser_runtime().navigate_session(session_id, safe_url)
        executed = ok
    else:
        host = urlparse(safe_url).hostname or safe_url
        snap = BrowserPageSnapshot(
            url=safe_url,
            title=f"Preview Target: {host}",
            text_excerpt=(
                f"Guided Preview ready on {safe_url}. Start Live Browser Co-Pilot to interact with this site in Chromium."
            ),
            detected_human_gate=False,
            captured_at=now_iso,
        )
        executed = True
        msg = f"Updated session target URL to {safe_url} cleanly."

    updated = state.model_copy(
        update={
            "portal_url": safe_url,
            "last_page_snapshot": snap,
            "updated_at": now_iso,
        }
    )
    store.save_browser_session(updated, action="navigated", actor="founder")

    gate_found = bool(snap and snap.detected_human_gate)
    end_state = (
        SafeEndState.NEEDS_REVIEW
        if gate_found or not executed
        else SafeEndState.AUTO_VERIFIED
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type="navigate",
            executed=executed,
            page_snapshot=snap,
            plain_english_message=(
                f"{msg} Human Gate detected ({snap.detected_human_gate_reason}) — please handle that directly."
                if gate_found and snap is not None
                else msg
            ),
        )
    )


@router.post("/api/v1/browser/sessions/{session_id}/read-page")
def browser_session_read_page_endpoint(session_id: str) -> JSONResponse:
    """Read the current page title, safe visible text excerpt, and detect any Human Gate."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if state.live_browser_active:
        snap = get_browser_runtime().read_page_snapshot(session_id)
        if snap is None:
            return _safe_response(
                BrowserActionResponse(
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    session_id=session_id,
                    action_type="read_page",
                    executed=False,
                    plain_english_message="Could not read live browser page right now.",
                )
            )
    else:
        host = urlparse(state.portal_url).hostname or state.portal_url
        snap = state.last_page_snapshot or BrowserPageSnapshot(
            url=state.portal_url,
            title=f"Preview Mode: {host}",
            text_excerpt=(
                f"Guided Preview active on {state.portal_url}. Step: {state.steps[state.current_step_index].title}"
            ),
            detected_human_gate=state.waiting_for_human_gate,
            detected_human_gate_reason=state.active_human_gate_reason,
            captured_at=now_iso,
        )

    updated = state.model_copy(update={"last_page_snapshot": snap, "updated_at": now_iso})
    store.save_browser_session(updated, action="page_read", actor="founder")
    end_state = SafeEndState.NEEDS_REVIEW if snap.detected_human_gate else SafeEndState.AUTO_VERIFIED
    msg = (
        f"Read '{snap.title or snap.url}'. Human Gate detected: {snap.detected_human_gate_reason}"
        if snap.detected_human_gate
        else f"Read '{snap.title or snap.url}' cleanly."
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type="read_page",
            executed=True,
            page_snapshot=snap,
            plain_english_message=msg,
        )
    )


@router.post("/api/v1/browser/sessions/{session_id}/action")
def browser_session_action_endpoint(
    session_id: str, payload: BrowserActionRequest
) -> JSONResponse:
    """Perform a safe browser action (navigate, click_text, fill_label) while blocking auth/CAPTCHA/payment targets."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    act_type = payload.action_type.strip().lower()
    if act_type not in {"navigate", "click_text", "fill_label"}:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type=act_type,
                executed=False,
                plain_english_message="Unsupported browser action. Use navigate, click_text, or fill_label.",
            )
        )

    try:
        if act_type == "navigate":
            validate_public_web_url(payload.target)
        else:
            page_context = (
                state.last_page_snapshot.text_excerpt[:400]
                if state.last_page_snapshot
                else ""
            )
            verdict = check_browser_safety(
                action_type=act_type,
                target=payload.target,
                value=payload.value,
                page_context=page_context,
            )
            if verdict.blocked:
                raise ValueError(verdict.plain_english_message)
            if not is_safe_action_target(payload.target):
                raise ValueError(
                    f"Blocked unsafe action target '{payload.target}'. Lemon never clicks or fills CAPTCHA, OTP, Aadhaar, password, DSC, or payment fields."
                )
        runtime = get_browser_runtime()
        try:
            ok, snap, msg = runtime.perform_safe_action(
                session_id,
                act_type,
                payload.target,
                payload.value,
                _safety_checked=True,
            )
        except TypeError:
            ok, snap, msg = runtime.perform_safe_action(
                session_id, act_type, payload.target, payload.value
            )
    except ValueError as exc:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type=act_type,
                executed=False,
                plain_english_message=str(exc),
            )
        )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if snap is not None:
        updated = state.model_copy(
            update={
                "portal_url": snap.url or state.portal_url,
                "last_page_snapshot": snap,
                "updated_at": now_iso,
            }
        )
        store.save_browser_session(updated, action=f"action_{act_type}", actor="founder")

    gate_found = bool(snap and snap.detected_human_gate)
    end_state = (
        SafeEndState.AUTO_VERIFIED
        if (ok and not gate_found)
        else SafeEndState.NEEDS_REVIEW
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type=act_type,
            executed=ok,
            page_snapshot=snap,
            plain_english_message=msg,
        )
    )
