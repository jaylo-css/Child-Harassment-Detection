"""Jinja2 environment, template filters and the context shared by every dashboard page."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import APP_DIR, Settings, get_settings
from app.detection import engines
from app.detection.stages import STAGE_DEFS, Stage
from app.models import Assessment, utcnow
from app.ui import gauge_svg, stage_legend, timeline_svg
from app.web import services

LEVEL_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}


def format_ago(dt: datetime | None) -> str:
    """Human-friendly relative time, e.g. "5 min ago"."""
    if dt is None:
        return "never"
    delta = utcnow() - dt
    if delta < timedelta(minutes=1):
        return "just now"
    if delta < timedelta(hours=1):
        return f"{int(delta.total_seconds() // 60)} min ago"
    if delta < timedelta(days=1):
        return f"{int(delta.total_seconds() // 3600)} h ago"
    return f"{delta.days} d ago"


templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.filters["ago"] = format_ago
templates.env.globals["LEVEL_ORDER"] = LEVEL_ORDER


def page_context(request: Request, active: str, **extra: Any) -> dict[str, Any]:
    """Context for full pages rendered from ``base.html`` (nav state, mode banner, sources)."""
    st = get_settings()
    sources = []
    if not st.simulator_mode:
        sources = [d for d in services.list_devices() if d["platform"] != "simulator"]
    return {
        "request": request,
        "active": active,
        "settings": st,
        "effective_engine": engines.effective_engine(st),
        "operator": st.operator_mode,
        "sources": sources,
        "stage_defs": STAGE_DEFS,
        **extra,
    }


def assessment_view(a: Assessment, st: Settings) -> dict[str, Any]:
    """Gauge, timeline and labels for rendering one assessment."""
    return {
        "a": a,
        "gauge": gauge_svg(a.score, a.level),
        "timeline": timeline_svg(a.timeline, st.thresholds),
        "legend": stage_legend(),
        "stage_labels": {k: STAGE_DEFS[Stage(k)].label for k in a.stage_evidence},
    }
