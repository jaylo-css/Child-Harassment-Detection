"""Operations shared by the JSON API, the WebSocket ingest and the dashboard.

Routers stay thin: they parse input, call one of these functions and render the result.
Process-wide objects (stream engine, broker) live on ``app.state`` and are reached through the
request or WebSocket connection, so nothing here depends on a module-level app instance.
"""

from __future__ import annotations

import io
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import qrcode
import qrcode.image.svg
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from markupsafe import Markup
from sqlmodel import Session, select
from starlette.requests import HTTPConnection

from app import devices as devmod
from app.alerts.broker import Broker
from app.config import RUNTIME_EDITABLE, get_settings, settings_holder
from app.db import session_scope
from app.detection import engines
from app.detection.stages import STAGE_DEFS, Stage
from app.detection.stream import StreamEngine
from app.models import Alert, AppSetting, Assessment, AssessmentRow
from app.privacy.retention import purge

log = logging.getLogger("guardian")

DEVICE_TOUCH_INTERVAL_S = 30
OVERRIDES_KEY = "runtime_overrides"


# -- process-wide state ---------------------------------------------------------------------------
def stream_engine(conn: HTTPConnection) -> StreamEngine:
    return conn.app.state.engine


def broker(conn: HTTPConnection) -> Broker:
    return conn.app.state.broker


def touch_device(conn: HTTPConnection, device_id: str, *, message: bool) -> None:
    """Record device activity, at most once per interval, to keep DB writes off the hot path."""
    last_touch: dict[tuple[str, bool], float] = conn.app.state.last_touch
    now = time.monotonic()
    if now - last_touch.get((device_id, message), 0.0) < DEVICE_TOUCH_INTERVAL_S:
        return
    last_touch[(device_id, message)] = now
    with session_scope() as s:
        devmod.touch(s, device_id, message=message)


def source_for(device: Any) -> str:
    return "simulator" if device.platform == "simulator" else "device"


def sse_response(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# -- alerts ---------------------------------------------------------------------------------------
def alert_to_dict(a: Alert) -> dict[str, Any]:
    return {
        "id": a.id,
        "conversation_id": a.conversation_id,
        "platform": a.platform,
        "level": a.level,
        "score": a.score,
        "created_at": a.created_at.isoformat(),
        "stages": a.stages,
        "stage_labels": [STAGE_DEFS[Stage(x)].label for x in a.stages if x in Stage.__members__],
        "excerpts": a.excerpts,
        "suggested_actions": a.suggested_actions,
        "summary": a.summary,
        "acknowledged": a.acknowledged,
    }


def list_alerts(limit: int = 100) -> list[dict[str, Any]]:
    with session_scope() as s:
        rows = s.exec(select(Alert).order_by(Alert.created_at.desc()).limit(limit)).all()
        return [alert_to_dict(a) for a in rows]


def _alert_or_404(s: Session, alert_id: str) -> Alert:
    alert = s.get(Alert, alert_id)
    if alert is None:
        raise HTTPException(404, "alert not found")
    return alert


def get_alert(alert_id: str) -> dict[str, Any]:
    with session_scope() as s:
        return alert_to_dict(_alert_or_404(s, alert_id))


def acknowledge_alert(alert_id: str) -> dict[str, Any]:
    with session_scope() as s:
        alert = _alert_or_404(s, alert_id)
        alert.acknowledged = True
        s.add(alert)
        s.commit()
        return alert_to_dict(alert)


# -- assessments ----------------------------------------------------------------------------------
def save_assessment(a: Assessment) -> None:
    """Persist scores and stage evidence only; message text is never stored."""
    with session_scope() as s:
        s.add(
            AssessmentRow(
                conversation_id=a.conversation_id,
                engine=a.engine,
                score=a.score,
                level=a.level,
                stages_detected=a.stages_detected,
                timeline=[p.model_dump() for p in a.timeline],
                components=a.components,
                explanation=a.explanation,
            )
        )
        s.commit()


# -- devices and pairing --------------------------------------------------------------------------
def list_devices() -> list[dict[str, Any]]:
    with session_scope() as s:
        return devmod.list_devices(s, get_settings().device_silence_hours)


def server_url(conn: HTTPConnection) -> str:
    # RENDER_EXTERNAL_URL is set automatically on Render web services.
    url = get_settings().public_url or os.environ.get("RENDER_EXTERNAL_URL") or str(conn.base_url)
    return url.rstrip("/")


def ingest_ws_url(conn: HTTPConnection) -> str:
    base = server_url(conn)
    return base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws/ingest"


def create_pairing(conn: HTTPConnection) -> dict[str, Any]:
    with session_scope() as s:
        code, expires = devmod.create_pairing_code(s, get_settings().pairing_code_ttl_seconds)
    server = server_url(conn)
    payload = json.dumps({"v": 1, "server": server, "code": code}, separators=(",", ":"))
    return {"code": code, "expires_at": expires.isoformat(), "server_url": server, "qr_payload": payload}


def qr_svg(payload: str) -> Markup:
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    return Markup(svg[svg.find("<svg") :])


# -- runtime settings -----------------------------------------------------------------------------
def settings_snapshot() -> dict[str, Any]:
    st = get_settings()
    return {
        "engine": st.engine,
        "effective_engine": engines.effective_engine(st),
        "llm_available": st.llm_available,
        "thresholds": st.thresholds.model_dump(),
        "retention_days": st.retention_days,
        "redaction_enabled": st.redaction_enabled,
        "alert_cooldown_seconds": st.alert_cooldown_seconds,
    }


def update_settings(changes: dict[str, Any]) -> None:
    """Validate and apply operator changes, then persist them. Raises ValueError/ValidationError."""
    settings_holder.apply_overrides(changes)
    with session_scope() as s:
        row = s.get(AppSetting, OVERRIDES_KEY) or AppSetting(key=OVERRIDES_KEY)
        row.value = settings_holder.overrides
        s.add(row)
        s.commit()


def load_saved_settings() -> None:
    with session_scope() as s:
        row = s.get(AppSetting, OVERRIDES_KEY)
        saved = row.value if row and isinstance(row.value, dict) else {}
    try:
        settings_holder.apply_overrides({k: v for k, v in saved.items() if k in RUNTIME_EDITABLE})
    except ValueError:  # pydantic.ValidationError subclasses ValueError
        log.warning("ignoring invalid saved settings")


def run_retention_purge() -> dict[str, int]:
    st = get_settings()
    with session_scope() as s:
        return purge(s, st.retention_days, st.conversation_ttl_seconds)
