"""
Exercise media service
======================
Flow for every exercise (new ones are picked up automatically after each sync):

1. The external catalogs are copied once into `media_catalog` (a few small
   requests per call, resumable, so it fits in short serverless requests).
2. The exercise name is matched locally against that copy: hand-checked pins
   first, then the scorer in matching.py. No API call is needed to match.
3. The best match is downloaded ONCE and stored in `exercise_media`:
   ExerciseDB GIF if there's a good one, otherwise free-exercise-db photos
   (as an animated SVG). Nothing good -> NOT_FOUND and the old picture stays.
4. A wrong match can be replaced from the exercise page; that choice is locked.
"""

import json
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session, defer

from ..database.models import AppMeta, Exercise, ExerciseMedia, MediaCatalog
from . import providers
from .matching import pinned_for, rank, search_score

logger = logging.getLogger("media")

SOURCES = ("freedb", "exercisedb")  # freedb first: one request, then the slow paginated one
MIN_SCORE = 0.75          # below this the automatic match is not trusted
GIF_PREFERENCE = 0.10     # ExerciseDB (animated) wins unless free-exercise-db is clearly better
RETRY_AFTER = timedelta(days=3)
PAGE_PAUSE_S = 0.8        # between ExerciseDB pages (it rate-limits hard)
DOWNLOAD_PAUSE_S = 0.3


# ------------------------------------------------------------------ app_meta helpers
def _meta_get(db: Session, key: str) -> Optional[str]:
    row = db.get(AppMeta, key)
    return row.value if row else None


def _meta_set(db: Session, key: str, value: Optional[str]) -> None:
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=value))
    else:
        row.value = value


# ------------------------------------------------------------------ catalog
def catalog_status(db: Session) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for src in SOURCES:
        count = db.query(MediaCatalog).filter(MediaCatalog.source == src).count()
        out[src] = {"rows": count, "complete": bool(_meta_get(db, f"catalog_done:{src}"))}
    out["ready"] = all(out[s]["complete"] for s in SOURCES)
    return out


def _upsert(db: Session, rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    src = rows[0]["source"]
    ids = [r["external_id"] for r in rows]
    existing = {
        c.external_id: c
        for c in db.query(MediaCatalog).filter(MediaCatalog.source == src, MediaCatalog.external_id.in_(ids)).all()
    }
    for r in rows:
        c = existing.get(r["external_id"])
        if c is None:
            c = MediaCatalog(source=src, external_id=r["external_id"])
            db.add(c)
            existing[r["external_id"]] = c
        elif c.media_url is None and _details(c).get("broken"):
            continue  # its media is known to be dead: keep it out of the matching
        c.name = r["name"][:200]
        c.equipment = (r.get("equipment") or "")[:200]
        c.target = (r.get("target") or "")[:200]
        c.media_url = r.get("media_url")
        c.details_json = json.dumps(r.get("details") or {})
    return len(rows)


def refresh_catalog(db: Session, deadline: float, reset: bool = False) -> Dict[str, Any]:
    """Loads whatever is missing of the catalogs until `deadline` (time.monotonic())."""
    if reset:
        for src in SOURCES:
            _meta_set(db, f"catalog_done:{src}", None)
            _meta_set(db, f"catalog_cursor:{src}", None)
        db.commit()
    errors: List[str] = []

    if not _meta_get(db, "catalog_done:freedb") and time.monotonic() < deadline:
        try:
            _upsert(db, providers.freedb_all())
            _meta_set(db, "catalog_done:freedb", datetime.utcnow().isoformat())
            db.commit()
        except Exception as e:
            db.rollback()
            errors.append(f"free-exercise-db: {e}")

    if not _meta_get(db, "catalog_done:exercisedb"):
        cursor = _meta_get(db, "catalog_cursor:exercisedb")
        while time.monotonic() < deadline:
            try:
                rows, nxt = providers.exercisedb_page(cursor)
            except Exception as e:
                db.rollback()
                errors.append(f"ExerciseDB: {e}")
                break
            _upsert(db, rows)
            if nxt is None:
                _meta_set(db, "catalog_done:exercisedb", datetime.utcnow().isoformat())
                _meta_set(db, "catalog_cursor:exercisedb", None)
                db.commit()
                break
            cursor = nxt
            _meta_set(db, "catalog_cursor:exercisedb", cursor)
            db.commit()  # progress survives a timeout
            time.sleep(PAGE_PAUSE_S)

    _invalidate_catalog_cache()
    status = catalog_status(db)
    if errors:
        status["errors"] = errors
    return status


_catalog_cache: Dict[str, Any] = {"at": None, "rows": None}


def _invalidate_catalog_cache() -> None:
    _catalog_cache.update(at=None, rows=None)


def _catalog_rows(db: Session) -> Dict[str, List[Tuple[str, str, str]]]:
    """source -> [(external_id, name, equipment)], cached ~10 min per process."""
    if _catalog_cache["rows"] is not None and time.monotonic() - _catalog_cache["at"] < 600:
        return _catalog_cache["rows"]
    out: Dict[str, List[Tuple[str, str, str]]] = {s: [] for s in SOURCES}
    for src, ext, name, equip in db.query(
        MediaCatalog.source, MediaCatalog.external_id, MediaCatalog.name, MediaCatalog.equipment
    ).filter(MediaCatalog.media_url.isnot(None)).all():  # broken entries (dead GIF) are skipped
        out.setdefault(src, []).append((ext, name, equip or ""))
    _catalog_cache.update(at=time.monotonic(), rows=out)
    return out


def _catalog_entry(db: Session, source: str, external_id: str) -> Optional[MediaCatalog]:
    return (
        db.query(MediaCatalog)
        .filter(MediaCatalog.source == source, MediaCatalog.external_id == external_id)
        .first()
    )


# ------------------------------------------------------------------ matching
def find_candidates(db: Session, display_name: str) -> Tuple[List[Tuple[MediaCatalog, float, str]], float]:
    """
    Ordered list of good matches [(entry, score, how)] (how = pinned | auto) and the best score seen.
    Several are returned because some catalog GIFs are dead (404): the next one is tried then.
    """
    out: List[Tuple[MediaCatalog, float, str]] = []
    pin = pinned_for(display_name)
    if pin:
        entry = _catalog_entry(db, *pin)
        if entry is not None and entry.media_url:
            out.append((entry, 1.0, "pinned"))

    rows = _catalog_rows(db)
    ranked: List[Tuple[float, str, str, float]] = []  # (sort key, source, id, score)
    best = 0.0
    for src, n in (("exercisedb", 4), ("freedb", 2)):
        for sc, row in rank(display_name, rows.get(src, []), n):
            best = max(best, sc)
            if sc >= MIN_SCORE:
                # ExerciseDB is animated: it wins unless free-exercise-db is clearly better
                ranked.append((sc + (GIF_PREFERENCE if src == "exercisedb" else 0.0), src, row[0], sc))
    ranked.sort(key=lambda x: -x[0])
    seen = {(e.source, e.external_id) for e, _, _ in out}
    for _, src, ext, sc in ranked:
        if (src, ext) in seen:
            continue
        entry = _catalog_entry(db, src, ext)
        if entry is not None:
            out.append((entry, sc, "auto"))
            seen.add((src, ext))
    return out, (1.0 if out and out[0][2] == "pinned" else best)


def find_best(db: Session, display_name: str) -> Tuple[Optional[MediaCatalog], float, str]:
    """Returns (catalog entry or None, score, how) where how = pinned | auto | none."""
    cands, best = find_candidates(db, display_name)
    if not cands:
        return None, best, "none"
    return cands[0]


def _mark_broken(db: Session, entry: MediaCatalog, reason: str) -> None:
    d = _details(entry)
    d["broken"] = reason
    entry.details_json = json.dumps(d)
    entry.media_url = None
    db.commit()
    _invalidate_catalog_cache()


def search_candidates(db: Session, query: str, limit: int = 12) -> List[Dict[str, Any]]:
    """For the manual picker: local catalog search across both sources (GIFs first on ties)."""
    rows = _catalog_rows(db)
    scored = []
    for src, items in rows.items():
        for ext, name, equip in items:
            s = search_score(query, f"{name} {equip}")
            if s > 0:
                scored.append((s + (0.05 if src == "exercisedb" else 0.0), src, ext))
    scored.sort(key=lambda x: -x[0])
    out: List[Dict[str, Any]] = []
    for _, src, ext in scored[:limit]:
        e = _catalog_entry(db, src, ext)
        if e is None or not e.media_url:
            continue
        d = _details(e)
        out.append({
            "source": src,
            "external_id": ext,
            "name": e.name,
            "gif_url": e.media_url,
            "target_muscles": d.get("target_muscles", []),
            "equipments": d.get("equipments", []),
        })
    return out


# ------------------------------------------------------------------ storage
def _details(entry: MediaCatalog) -> Dict[str, Any]:
    try:
        return json.loads(entry.details_json or "{}")
    except ValueError:
        return {}


def _download_media(entry: MediaCatalog) -> Tuple[bytes, str]:
    if entry.source == "freedb":
        urls = _details(entry).get("images") or ([entry.media_url] if entry.media_url else [])
        frames = []
        for u in urls[:2]:
            frames.append(providers.download(u))
            time.sleep(DOWNLOAD_PAUSE_S)
        if len(frames) == 1:
            return frames[0]
        return providers.photos_to_animated_svg(frames), "image/svg+xml"
    return providers.download(entry.media_url)


def _store(row: ExerciseMedia, entry: MediaCatalog, score: Optional[float]) -> None:
    data, ctype = _download_media(entry)
    d = _details(entry)
    row.source = entry.source
    row.status = "OK"
    row.external_id = entry.external_id
    row.external_name = entry.name
    row.source_url = entry.media_url
    row.content_type = ctype
    row.data = data
    row.target_muscles = json.dumps(d.get("target_muscles") or [])
    row.secondary_muscles = json.dumps(d.get("secondary_muscles") or [])
    row.equipments = json.dumps(d.get("equipments") or [])
    row.instructions = json.dumps(d.get("instructions") or [])
    row.match_score = score
    row.message = None
    row.updated_at = datetime.utcnow()


def _get_row(db: Session, exercise: Exercise) -> ExerciseMedia:
    row = db.query(ExerciseMedia).filter(ExerciseMedia.exercise_id == exercise.id).first()
    if row is None:
        row = ExerciseMedia(exercise_id=exercise.id, status="PENDING", source="exercisedb", locked=False)
        db.add(row)
    return row


def ensure_media(db: Session, exercise: Exercise, force: bool = False) -> ExerciseMedia:
    """Finds and downloads the demo for one exercise (skips locked/OK rows unless force)."""
    row = _get_row(db, exercise)
    if row.locked and not force:
        return row
    if row.status == "OK" and not force:
        return row
    try:
        cands, best = find_candidates(db, exercise.display_name)
        if not (cands and cands[0][2] == "pinned") and not catalog_status(db)["ready"]:
            # don't guess against a half-loaded catalog
            row.status = "PENDING"
            row.message = "Exercise catalog still loading"
            db.commit()
            return row
        stored = False
        for entry, score, how in cands:
            try:
                _store(row, entry, score)
            except providers.ProviderError as e:
                if e.status in (403, 404, 410, 415):
                    logger.info(f"Dead media for {entry.source}:{entry.external_id} ({e}), trying the next match")
                    _mark_broken(db, entry, str(e))
                    continue
                raise
            row.message = "Hand-picked match" if how == "pinned" else None
            stored = True
            break
        if not stored:
            row.status = "NOT_FOUND"
            row.match_score = best
            row.message = f"No confident match (best score {best})"
            row.updated_at = datetime.utcnow()
    except Exception as e:
        row.status = "ERROR"
        row.message = str(e)[:500]
        row.updated_at = datetime.utcnow()
        logger.warning(f"Media failed for {exercise.display_name}: {e}")
    db.commit()
    return row


def set_media_choice(db: Session, exercise: Exercise, external_id: str, source: str = "exercisedb") -> ExerciseMedia:
    """The user picked a specific catalog entry: download it and lock the choice."""
    entry = _catalog_entry(db, source, external_id)
    if entry is None and source == "exercisedb":
        live = providers.exercisedb_get(external_id)
        if live:
            _upsert(db, [live])
            db.flush()
            entry = _catalog_entry(db, source, external_id)
    if entry is None:
        raise ValueError("Exercise not found in the catalog")
    row = _get_row(db, exercise)
    try:
        _store(row, entry, None)
    except providers.ProviderError as e:
        if e.status in (403, 404, 410, 415):
            _mark_broken(db, entry, str(e))
            raise ValueError("That animation no longer exists at the source, pick another one")
        raise
    row.locked = True
    row.message = "Chosen by you"
    db.commit()
    return row


def fill_missing_media(db: Session, max_items: int = 8, time_budget_s: float = 8.0) -> Dict[str, Any]:
    """
    Called after each sync and by the "Download missing animations" button.
    Loads the catalog first (resumable), then fills exercises without media,
    all within a small time budget. Call again while `remaining` > 0.
    """
    deadline = time.monotonic() + time_budget_s
    catalog = catalog_status(db)
    if not catalog["ready"]:
        catalog = refresh_catalog(db, deadline)

    rows = {r.exercise_id: r for r in db.query(ExerciseMedia).options(defer(ExerciseMedia.data)).all()}
    now = datetime.utcnow()
    todo: List[Exercise] = []
    for ex in db.query(Exercise).order_by(Exercise.id.asc()).all():
        if "unknown" in (ex.display_name or "").lower():
            continue
        r = rows.get(ex.id)
        if r is None or r.status == "PENDING":
            todo.append(ex)
        elif r.status in ("NOT_FOUND", "ERROR") and not r.locked and (now - (r.updated_at or now)) > RETRY_AFTER:
            todo.append(ex)

    done = found = 0
    for ex in todo[:max_items]:
        if time.monotonic() > deadline:
            break
        if not catalog["ready"]:
            pin = pinned_for(ex.display_name)
            if not pin or _catalog_entry(db, *pin) is None:
                continue  # wait for the full catalog before guessing
        row = ensure_media(db, ex, force=True)
        done += 1
        found += 1 if row.status == "OK" else 0
        time.sleep(DOWNLOAD_PAUSE_S)

    invalidate_versions()
    remaining = len(todo) - done
    return {
        "checked": done,
        "found": found,
        "remaining": max(remaining, 0),
        "catalog": catalog,
        # keep calling while the catalog loads, even if no exercise was processed this time
        "more": remaining > 0 and (done > 0 or not catalog["ready"]),
    }


# ------------------------------------------------------------------ read helpers
_version_cache: Dict[str, Any] = {"at": None, "map": {}}  # at=None: never loaded (a fresh serverless VM has a tiny monotonic clock)


def media_versions(db: Session, max_age_s: float = 60.0) -> Dict[int, int]:
    """exercise_id -> version (timestamp) for exercises with stored media. Cached ~1 min per process."""
    if _version_cache["at"] is not None and time.monotonic() - _version_cache["at"] < max_age_s:
        return _version_cache["map"]
    rows = (
        db.query(ExerciseMedia.exercise_id, ExerciseMedia.updated_at)
        .filter(ExerciseMedia.status == "OK")
        .all()
    )
    m = {ex_id: int((ts or datetime.utcnow()).timestamp()) for ex_id, ts in rows}
    _version_cache.update(at=time.monotonic(), map=m)
    return m


def invalidate_versions() -> None:
    _version_cache["at"] = None


def media_path(exercise_id: int, version: int) -> str:
    return f"/api/exercises/{exercise_id}/media?v={version}"


def media_info(row: Optional[ExerciseMedia]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None

    def _list(v: Optional[str]) -> List[str]:
        try:
            return json.loads(v) if v else []
        except Exception:
            return []

    return {
        "status": row.status,
        "source": row.source,
        "external_id": row.external_id,
        "external_name": row.external_name,
        "target_muscles": _list(row.target_muscles),
        "secondary_muscles": _list(row.secondary_muscles),
        "equipments": _list(row.equipments),
        "instructions": _list(row.instructions),
        "locked": row.locked,
        "match_score": row.match_score,
        "message": row.message,
    }
