"""
Manual sessions (therapy / strengthening / mobility) logged by hand.
"""

import hashlib
import json
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import or_
from sqlalchemy.orm import Session, defer

from ..database.models import AppMeta, ManualPhoto, ManualSession

PINS_KEY = "manual_pins"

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


def has_photo_expr():
    return or_(ManualSession.photo_data.isnot(None), ManualSession.photo_id.isnot(None))


def template_key(category: str, title: str) -> str:
    return f"{category}|{(title or '').strip().lower()}"


def store_photo(db: Session, data_url: str) -> int:
    """Saves a photo once: identical images share a single row."""
    digest = hashlib.sha256(data_url.encode("utf-8")).hexdigest()
    row = db.query(ManualPhoto).filter(ManualPhoto.sha256 == digest).first()
    if row is None:
        row = ManualPhoto(sha256=digest, data=data_url)
        db.add(row)
        db.flush()
    return row.id


def photo_ref_of(db: Session, session_id: Optional[int]) -> Optional[int]:
    """photo_id of an existing session (moving a legacy inline photo into the shared table first)."""
    if not session_id:
        return None
    m = db.get(ManualSession, session_id)
    if m is None:
        return None
    if m.photo_id:
        return m.photo_id
    if m.photo_data:
        m.photo_id = store_photo(db, m.photo_data)
        m.photo_data = None
        return m.photo_id
    return None


def prune_photos(db: Session) -> int:
    """Deletes shared photos nobody uses any more."""
    used = [r[0] for r in db.query(ManualSession.photo_id).filter(ManualSession.photo_id.isnot(None)).distinct().all()]
    q = db.query(ManualPhoto)
    if used:
        q = q.filter(ManualPhoto.id.notin_(used))
    n = q.delete(synchronize_session="fetch")
    return n


def optimize_photos(db: Session) -> Dict[str, int]:
    """Moves every legacy inline photo into the shared table (identical ones collapse into one row)."""
    moved = 0
    rows = db.query(ManualSession).filter(ManualSession.photo_data.isnot(None), ManualSession.photo_id.is_(None)).all()
    for m in rows:
        m.photo_id = store_photo(db, m.photo_data)
        m.photo_data = None
        moved += 1
    db.flush()
    removed = prune_photos(db)
    return {"moved": moved, "unique_photos": db.query(ManualPhoto).count(), "removed_orphans": removed}


def to_full_dict(m: ManualSession, include_photo: bool = True) -> Dict[str, Any]:
    meta = category_meta(m.category)
    photo = None
    if include_photo:
        photo = m.photo.data if m.photo_id and m.photo else m.photo_data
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
        "photo_data": photo,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def manual_templates(db: Session) -> List[Dict[str, Any]]:
    """
    One entry per (category, title) already logged, most recent first, so a session that repeats
    (same physio sheet on Tuesday and Thursday) can be re-used instead of typed again.
    `photo_from` is the id of the newest session of that group that has a photo.
    """
    rows = (
        db.query(ManualSession, has_photo_expr().label("has_photo"))
        .options(defer(ManualSession.photo_data))
        .order_by(ManualSession.session_date.desc(), ManualSession.id.desc())
        .all()
    )
    pins = get_pins(db)
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for m, has_photo in rows:
        key = (m.category, (m.title or "").strip().lower())
        g = groups.get(key)
        if g is None:
            meta = category_meta(m.category)
            g = groups[key] = {
                "id": m.id,
                "category": m.category,
                "category_label": meta["label"],
                "emoji": meta["emoji"],
                "title": m.title,
                "description": m.description,
                "duration_minutes": m.duration_minutes,
                "start_time": m.start_time,
                "last_date": m.session_date.isoformat(),
                "times_used": 0,
                "photo_from": None,
                "pinned": template_key(m.category, m.title) in pins,
            }
        g["times_used"] += 1
        if has_photo and g["photo_from"] is None:
            g["photo_from"] = m.id
    # pinned first, then most recent (rows already come newest first)
    return sorted(groups.values(), key=lambda g: 0 if g["pinned"] else 1)


def get_pins(db: Session) -> List[str]:
    row = db.get(AppMeta, PINS_KEY)
    try:
        v = json.loads(row.value) if row and row.value else []
    except ValueError:
        v = []
    return [x for x in v if isinstance(x, str)]


def _set_pins(db: Session, pins: List[str]) -> None:
    row = db.get(AppMeta, PINS_KEY)
    value = json.dumps(sorted(set(pins)))
    if row is None:
        db.add(AppMeta(key=PINS_KEY, value=value))
    else:
        row.value = value


def set_template_pinned(db: Session, category: str, title: str, pinned: bool) -> None:
    key = template_key(category, title)
    pins = [p for p in get_pins(db) if p != key]
    if pinned:
        pins.append(key)
    _set_pins(db, pins)


def rename_template(db: Session, category: str, title: str, new_title: str) -> int:
    """Renames every logged session of that group (and keeps its pin). Returns how many were renamed."""
    new_title = new_title.strip()
    old_key = template_key(category, title)
    n = 0
    for m in db.query(ManualSession).options(defer(ManualSession.photo_data)).filter(ManualSession.category == category).all():
        if template_key(m.category, m.title) == old_key:
            m.title = new_title
            n += 1
    pins = get_pins(db)
    if old_key in pins:
        _set_pins(db, [new_key for new_key in pins if new_key != old_key] + [template_key(category, new_title)])
    return n


def manual_sessions_between(db: Session, start: date, end: date) -> List[Tuple[ManualSession, bool]]:
    """Calendar listing: the (large) photo column is not loaded, only whether it exists."""
    return (
        db.query(ManualSession, has_photo_expr().label("has_photo"))
        .options(defer(ManualSession.photo_data))
        .filter(ManualSession.session_date >= start)
        .filter(ManualSession.session_date <= end)
        .order_by(ManualSession.session_date.asc(), ManualSession.start_time.asc())
        .all()
    )
