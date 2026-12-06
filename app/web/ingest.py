"""WebSocket ingestion for paired phones and the simulator.

Protocol (JSON frames)::

    -> {"type": "auth", "token": ...}        only if no ``Authorization: Bearer`` header was sent
    <- {"type": "ready", "device_id": ...}
    -> {"type": "event", "event": {MessageEvent}}
    <- {"type": "ack", "event_id": ..., "conversation_key": ...}
       or {"type": "nack", "event_id": ..., "error": ..., ["retry": true]}
    -> {"type": "ping"}                      <- {"type": "pong"}

An ack means the server has taken responsibility for the event, so the phone may delete it.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app import devices as devmod
from app.db import session_scope
from app.models import Device, MessageEvent
from app.security import bearer_token
from app.web import services

AUTH_TIMEOUT_S = 10
CLOSE_UNAUTHORIZED = 4401
CLOSE_UNSUPPORTED_DATA = 1003

router = APIRouter()


async def _authenticate(ws: WebSocket) -> Device | None:
    token = bearer_token(ws.headers)
    if token is None:
        first = await asyncio.wait_for(ws.receive_json(), timeout=AUTH_TIMEOUT_S)
        if isinstance(first, dict) and first.get("type") == "auth":
            token = first.get("token")
    with session_scope() as s:
        return devmod.authenticate(s, token)


def _handle_event(ws: WebSocket, dev: Device, raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and enqueue one event; return the ack/nack frame to send back."""
    try:
        event = MessageEvent.model_validate(raw)
    except ValidationError:
        return {"type": "nack", "event_id": raw.get("event_id"), "error": "invalid event"}
    try:
        key = services.stream_engine(ws).submit(event, services.source_for(dev), dev.id)
    except asyncio.QueueFull:
        return {"type": "nack", "event_id": event.event_id, "error": "busy", "retry": True}
    services.touch_device(ws, dev.id, message=True)
    return {"type": "ack", "event_id": event.event_id, "conversation_key": key}


@router.websocket("/ws/ingest")
async def ingest(ws: WebSocket) -> None:
    await ws.accept()
    try:
        dev = await _authenticate(ws)
        if dev is None:
            await ws.send_json({"type": "error", "error": "unauthorized"})
            await ws.close(code=CLOSE_UNAUTHORIZED)
            return
        await ws.send_json({"type": "ready", "device_id": dev.id})
        services.touch_device(ws, dev.id, message=False)
        while True:
            frame = await ws.receive_json()
            kind = frame.get("type") if isinstance(frame, dict) else None
            if kind == "ping":
                services.touch_device(ws, dev.id, message=False)
                reply = {"type": "pong"}
            elif kind == "event":
                raw = frame.get("event")
                reply = _handle_event(ws, dev, raw if isinstance(raw, dict) else {})
            else:
                reply = {"type": "nack", "error": "unknown frame type"}
            await ws.send_json(reply)
    except (WebSocketDisconnect, TimeoutError):
        return
    except (ValueError, json.JSONDecodeError):
        with suppress(Exception):
            await ws.close(code=CLOSE_UNSUPPORTED_DATA)
