"""Guardian dashboard: server-rendered pages (Jinja2) with HTMX partial updates."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from app import devices as devmod
from app.alerts.escalation import load_resources
from app.config import Settings, get_settings
from app.db import session_scope
from app.detection.pipeline import analyze as run_analysis
from app.ingest.parsers import ChatMessage, ParseError, parse_auto, participants, to_scored
from app.ingest.sources.scenarios import list_scenarios
from app.models import Assessment
from app.privacy.redact import redact
from app.security import dashboard_auth, operator_required
from app.web import services
from app.web.schemas import MAX_MESSAGES, MAX_UPLOAD_BYTES, SettingsUpdate
from app.web.templating import assessment_view, page_context, templates

ENGINES = ("baseline", "llm", "ensemble")

guardian = APIRouter(dependencies=[Depends(dashboard_auth)], default_response_class=HTMLResponse)
operator = APIRouter(dependencies=[Depends(operator_required)], default_response_class=HTMLResponse)


def _render(request: Request, template: str, context: dict[str, Any], status_code: int = 200):
    return templates.TemplateResponse(request, template, context, status_code=status_code)


# -- alerts ---------------------------------------------------------------------------------------
@guardian.get("/")
def index() -> RedirectResponse:
    return RedirectResponse("/alerts", status_code=303)


@guardian.get("/alerts")
def alerts_page(request: Request):
    return _render(request, "alerts.html", page_context(request, "alerts", alerts=services.list_alerts()))


@guardian.get("/partials/alerts")
def alerts_partial(request: Request):
    return _render(request, "_alert_list.html", {"request": request, "alerts": services.list_alerts()})


@guardian.get("/alerts/{alert_id}")
def alert_detail(request: Request, alert_id: str):
    alert = services.get_alert(alert_id)
    resources = load_resources(get_settings().escalation_path)
    return _render(request, "alert_detail.html", page_context(request, "alerts", alert=alert, res=resources))


@guardian.post("/alerts/{alert_id}/ack")
def alert_ack(alert_id: str):
    services.acknowledge_alert(alert_id)
    return HTMLResponse('<span class="badge ok">Reviewed</span>')


# -- analyze an uploaded or pasted chat -----------------------------------------------------------
class InputError(Exception):
    """A user-facing problem with the submitted chat."""


async def _read_chat(text: str, upload: UploadFile | None) -> tuple[str, str | None]:
    """Return (content, filename) from the upload if present, else the pasted text."""
    if upload is None or not upload.filename:
        content, filename = text, None
    else:
        raw = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise InputError("File is larger than 2 MB.")
        content, filename = raw.decode("utf-8", errors="replace"), upload.filename
    if not content.strip():
        raise InputError("Paste a chat or choose a file.")
    return content, filename


def _parse_chat(content: str, filename: str | None) -> list[ChatMessage]:
    try:
        msgs = parse_auto(content, filename)
    except ParseError as exc:
        raise InputError(f"Could not read the chat: {exc}") from exc
    if len(msgs) > MAX_MESSAGES:
        raise InputError(f"Chats are limited to {MAX_MESSAGES} messages.")
    return msgs


def _operator_transcript(
    msgs: list[ChatMessage], names: list[str], child: str, a: Assessment, st: Settings
) -> list[dict[str, Any]]:
    """Transcript for the operator view: aliased and redacted unless redaction is turned off."""
    redacting = st.redaction_enabled
    others = [n for n in names if n != child]
    alias = {child: "Child", **{n: f"Other party {i + 1}" for i, n in enumerate(others)}}
    flagged = {h.message_id for h in a.signals}
    return [
        {
            "i": m.index,
            "sender": alias[m.sender] if redacting else m.sender,
            "is_child": m.sender == child,
            "text": redact(m.text, names) if redacting else m.text,
            "flag": m.index in flagged,
        }
        for m in msgs
    ]


@guardian.get("/analyze")
def analyze_page(request: Request):
    return _render(request, "analyze.html", page_context(request, "analyze", form={}))


@guardian.post("/analyze")
async def analyze_submit(
    request: Request,
    text: str = Form(""),
    child: str = Form(""),
    platform: str = Form(""),
    engine: str = Form(""),
    upload: UploadFile | None = File(None),
):
    content = text
    try:
        content, filename = await _read_chat(text, upload)
        msgs = _parse_chat(content, filename)
    except InputError as exc:
        form = {"text": content, "child": child, "platform": platform}
        return _render(
            request, "analyze.html", page_context(request, "analyze", form=form, error=str(exc)), 422
        )

    names = participants(msgs)
    if child not in names:
        # Second step: ask which participant is the child.
        form = {"text": content, "platform": platform, "engine": engine}
        error = "Pick which participant is the child." if child else None
        ctx = page_context(request, "analyze", form=form, participants=names, error=error)
        return _render(request, "analyze.html", ctx)

    st = get_settings()
    conversation_id = f"upload:{uuid.uuid4().hex[:12]}"
    a = run_analysis(
        to_scored(msgs, child),
        conversation_id,
        platform or None,
        engine=engine if engine in ENGINES else None,
    )
    services.save_assessment(a)
    transcript = _operator_transcript(msgs, names, child, a, st) if st.operator_mode else None
    ctx = page_context(
        request,
        "analyze",
        transcript=transcript,
        redacting=st.redaction_enabled,
        **assessment_view(a, st),
    )
    return _render(request, "assessment.html", ctx)


# -- devices --------------------------------------------------------------------------------------
@guardian.get("/devices")
def devices_page(request: Request):
    return _render(request, "devices.html", page_context(request, "devices", devices=services.list_devices()))


@guardian.get("/partials/devices")
def devices_partial(request: Request):
    ctx = {"request": request, "devices": services.list_devices(), "settings": get_settings()}
    return _render(request, "_devices.html", ctx)


@guardian.post("/devices/pair")
def devices_pair(request: Request):
    pairing = services.create_pairing(request)
    ctx = {"request": request, "p": pairing, "qr": services.qr_svg(pairing["qr_payload"])}
    return _render(request, "_pairing.html", ctx)


@guardian.post("/devices/{device_id}/revoke")
def devices_revoke(request: Request, device_id: str):
    with session_scope() as s:
        devmod.revoke(s, device_id)
    return devices_partial(request)


# -- simulator (operator only) --------------------------------------------------------------------
@operator.get("/simulator")
def simulator_page(request: Request):
    ctx = page_context(
        request, "simulator", scenarios=list_scenarios(), sim_token=request.app.state.simulator_token
    )
    return _render(request, "simulator.html", ctx)


@operator.get("/partials/live")
def live_partial(request: Request, conversation: str):
    runtime = services.stream_engine(request).runtimes.get(conversation)
    if runtime is None:
        return HTMLResponse('<p class="muted">Waiting for the first message…</p>')
    view = assessment_view(runtime.scorer.assessment(), get_settings())
    return _render(request, "_live.html", {"request": request, **view})


# -- settings (operator only) ---------------------------------------------------------------------
@operator.get("/settings")
def settings_page(request: Request):
    return _render(request, "settings.html", page_context(request, "settings", saved=False, error=None))


@operator.post("/settings")
def settings_submit(
    request: Request,
    engine: str = Form(...),
    medium: float = Form(...),
    high: float = Form(...),
    critical: float = Form(...),
    retention_days: int = Form(...),
    alert_cooldown_seconds: int = Form(...),
    redaction_enabled: str | None = Form(None),
):
    error = None
    try:
        changes = SettingsUpdate(
            engine=engine,
            thresholds={"medium": medium, "high": high, "critical": critical},
            retention_days=retention_days,
            alert_cooldown_seconds=alert_cooldown_seconds,
            redaction_enabled=redaction_enabled is not None,
        )
        services.update_settings(changes.model_dump(exclude_none=True))
    except ValueError as exc:  # includes pydantic.ValidationError
        error = str(exc).splitlines()[0]
    ctx = page_context(request, "settings", saved=error is None, error=error)
    return _render(request, "settings.html", ctx)


routers = (guardian, operator)
