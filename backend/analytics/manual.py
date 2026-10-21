"""
Manual sessions (therapy / strengthening / mobility) logged by hand.
"""

from datetime import date
from typing import Any, Dict, List, Tuple

from sqlalchemy.orm import Session, defer

from ..database.models import ManualSession

CATEGORIES: Dict[str, Dict[str, str]] = {
    "therapy": {"label": "Physio / Therapy", "emoji": "🩺"},
    "strengthening": {"label": "Strengthening", "emoji": "🛡️"},
    "mobility": {"label": "Mobility & Stretch", "emoji": "🧘"},
    "other": {"label": "Other", "emoji": "✨"},
}


def category_meta(key: str) -> Dict[str, str]:
    return CATEGORIES.get(key or "", CATEGORIES["other"])


def to_calendar_item(m: ManualSession, has_photo: bool = False) -> Dict[str, Any]:
    """Shape compatible with Garmin activities in the calendar (type = MANUAL)."""
    meta = category_meta(m.category)
    return {
        "id": m.id,
        "garmin_activity_id": None,
        "name": m.title,
        "type": "MANUAL",
        "split": None,
        "start_time": m.start_time or "",
        "duration_minutes": float(m.duration_minutes or 0),
        "calories": None,
        "average_hr": None,
        "details": {
            "category": m.category,
            "category_label": meta["label"],
            "emoji": meta["emoji"],
            "has_photo": bool(has_photo),
            "description": (m.description or "")[:140],
        },
    }


def to_full_dict(m: ManualSession) -> Dict[str, Any]:
    meta = category_meta(m.category)
    return {
        "id": m.id,
        "session_date": m.session_date.isoformat(),
        "start_time": m.start_time,
        "category": m.category,
        "category_label": meta["label"],
        "emoji": meta["emoji"],
        "title": m.title,
        "description": m.description,
        "duration_minutes": m.duration_minutes,
        "photo_data": m.photo_data,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def manual_sessions_between(db: Session, start: date, end: date) -> List[Tuple[ManualSession, bool]]:
    """Calendar listing: the (large) photo column is not loaded, only whether it exists."""
    return (
        db.query(ManualSession, ManualSession.photo_data.isnot(None).label("has_photo"))
        .options(defer(ManualSession.photo_data))
        .filter(ManualSession.session_date >= start)
        .filter(ManualSession.session_date <= end)
        .order_by(ManualSession.session_date.asc(), ManualSession.start_time.asc())
        .all()
    )
