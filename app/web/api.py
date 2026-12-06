"""JSON API: analysis, alerts, live streams, device pairing and runtime settings."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import devices as devmod
from app.alerts.broker import sse_stream
from app.config import get_settings
from app.db import session_scope
from app.detection import engines
from app.detection.pipeline import analyze as run_analysis
from app.ingest.parsers import ChatMessage, ParseError, parse_timestamp, to_scored
from app.ingest.sources.scenarios import list_scenarios, load_scenario
from app.models import Device, MessageEvent, utcnow
from app.security import dashboard_auth, device_auth, operator_required
from app.web import services
from app.web.schemas import AnalyzeRequest, ClaimRequest, SettingsUpdate

MAX_ALERT_PAGE = 500

# Public: health check only. Everything else needs the dashboard password, a device token, or
# operator mode.
public = APIRouter()
guardian = APIRouter(prefix="/api", dependencies=[Depends(dashboard_auth)])
device = APIRouter(prefix="/api")
operator = APIRouter(prefix="/api", dependencies=[Depends(operator_required)])


@public.get("/healthz")
def healthz(request: Request) -> dict[str, Any]:
    return {
        "ok": True,
        "engine": engines.effective_engine(get_settings()),
        "stream": services.stream_engine(request).stats(),
    }


# -- guardian -------------------------------------------------------------------------------------
@guardian.post("/analyze")
def analyze(req: AnalyzeRequest) -> JSONResponse:
    msgs = [
        ChatMessage(index=i, sender=m.sender, text=m.text, timestamp=parse_timestamp(m.timestamp))
        for i, m in enumerate(req.messages)
    ]
    try:
        scored = to_scored(msgs, req.child)
    except ParseError as exc:
        raise HTTPException(422, str(exc)) from exc
    a = run_analysis(scored, f"upload:{uuid.uuid4().hex[:12]}", req.platform, engine=req.engine)
    services.save_assessment(a)
    return JSONResponse(a.model_dump(mode="json", exclude={"signals"}))


@guardian.get("/alerts")
def alerts(limit: int = 100) -> list[dict[str, Any]]:
    return services.list_alerts(min(max(limit, 1), MAX_ALERT_PAGE))


@guardian.get("/alerts/stream")
async def alerts_stream(request: Request, max_events: int | None = None) -> StreamingResponse:
    return services.sse_response(sse_stream(services.broker(request), {"alert"}, max_events=max_events))


@guardian.get("/live/stream")
async def live_stream(
    request: Request, conversation: str | None = None, max_events: int | None = None
) -> StreamingResponse:
    def only_this_conversation(topic: str, data: dict) -> bool:
        return conversation is None or topic != "score" or data.get("conversation_id") == conversation

    events = sse_stream(
        services.broker(request), {"score", "alert"}, max_events=max_events, filter_fn=only_this_conversation
    )
    return services.sse_response(events)


@guardian.get("/alerts/{alert_id}")
def alert(alert_id: str) -> dict[str, Any]:
    return services.get_alert(alert_id)


@guardian.post("/alerts/{alert_id}/ack")
def alert_ack(alert_id: str) -> dict[str, Any]:
    return services.acknowledge_alert(alert_id)


@guardian.post("/devices/pair")
def pair(request: Request) -> dict[str, Any]:
    return services.create_pairing(request)


@guardian.get("/devices")
def devices() -> list[dict[str, Any]]:
    return services.list_devices()


@guardian.post("/devices/{device_id}/revoke")
def revoke(device_id: str) -> dict[str, Any]:
    with session_scope() as s:
        if not devmod.revoke(s, device_id):
            raise HTTPException(404, "device not found")
    return {"revoked": device_id}


# -- devices (one-time pairing code or bearer token) ----------------------------------------------
@device.post("/devices/claim")
def claim(req: ClaimRequest, request: Request) -> dict[str, Any]:
    with session_scope() as s:
        try:
            dev, token = devmod.claim(s, req.code, req.name, req.platform)
        except devmod.PairingError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"device_id": dev.id, "token": token, "ws_url": services.ingest_ws_url(request)}


@device.post("/devices/heartbeat")
def heartbeat(dev: Device = Depends(device_auth)) -> dict[str, Any]:
    with session_scope() as s:
        devmod.touch(s, dev.id)
    return {"ok": True, "server_time": utcnow().isoformat()}


@device.post("/events/message", status_code=202)
def event(event: MessageEvent, request: Request, dev: Device = Depends(device_auth)) -> dict[str, Any]:
    try:
        key = services.stream_engine(request).submit(event, services.source_for(dev), dev.id)
    except asyncio.QueueFull as exc:
        raise HTTPException(503, "scoring queue full, retry later") from exc
    services.touch_device(request, dev.id, message=True)
    return {"accepted": True, "event_id": event.event_id, "conversation_key": key}


# -- operator -------------------------------------------------------------------------------------
@operator.get("/settings")
def settings_get() -> dict[str, Any]:
    return services.settings_snapshot()


@operator.post("/settings")
def settings_post(upd: SettingsUpdate) -> dict[str, Any]:
    try:
        services.update_settings(upd.model_dump(exclude_none=True))
    except ValueError as exc:  # includes pydantic.ValidationError
        raise HTTPException(422, str(exc)) from exc
    return services.settings_snapshot()


@operator.get("/simulator/scenarios")
def scenarios() -> list[dict]:
    return list_scenarios()


@operator.get("/simulator/scenarios/{name}")
def scenario(name: str) -> dict:
    try:
        return load_scenario(name)
    except KeyError as exc:
        raise HTTPException(404, "unknown scenario") from exc


routers = (public, guardian, device, operator)
