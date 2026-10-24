"""
ExerciseDB media (animated GIFs + target muscles + instructions)
================================================================
Uses the free ExerciseDB V1 API (no key, ~1,500 exercises with GIFs):
    GET {base}/api/v1/exercises/search?q=<text>&limit=<n>
    GET {base}/api/v1/exercises/{exerciseId}

The GIF is downloaded ONCE and stored in our own database (exercise_media),
then served by GET /api/exercises/{id}/media. The app never depends on the
external API at runtime: if ExerciseDB goes down, images keep working.

New exercises: after every Garmin sync, exercises without media are looked up
automatically (fill_missing_media). If the automatic match is wrong, the user
can pick another one from the exercise page (that choice is locked).
"""

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session, defer

from ..database.models import Exercise, ExerciseMedia

logger = logging.getLogger("exercisedb")

BASE_URL = os.getenv("EXERCISEDB_BASE_URL", "https://oss.exercisedb.dev").rstrip("/")
TIMEOUT = 12
MAX_GIF_BYTES = 6 * 1024 * 1024
RETRY_AFTER = timedelta(days=3)  # NOT_FOUND / ERROR rows are retried after this
USER_AGENT = "TrainingAnalytics/1.0 (+personal app)"

# Better search terms for names that Garmin / this app use differently than ExerciseDB.
QUERY_HINTS: Dict[str, List[str]] = {
    "Smith Machine Bench Press": ["smith bench press"],
    "Barbell Bench Press": ["barbell bench press"],
    "Incline Dumbbell Bench Press": ["dumbbell incline bench press"],
    "Incline Dumbbell Flye": ["dumbbell incline fly"],
    "Pec Deck": ["lever seated fly", "pec deck fly"],
    "Reverse Pec Deck": ["lever seated reverse fly", "reverse fly machine"],
    "Body Weight Dip": ["chest dip", "triceps dip"],
    "Triceps Pressdown": ["cable pushdown", "cable triceps pushdown"],
    "Cable Overhead Triceps Extension": ["cable overhead triceps extension"],
    "Dumbbell Lateral Raise": ["dumbbell lateral raise"],
    "Cable Lateral Raise": ["cable lateral raise", "cable one arm lateral raise"],
    "Military Press": ["barbell standing military press", "barbell military press"],
    "Face Pull": ["cable face pull", "cable rear delt row"],
    "Pull Up": ["assisted pull-up", "pull-up"],
    "Reverse Grip Pulldown": ["cable underhand pulldown", "cable reverse grip pulldown"],
    "V Grip Cable Row": ["cable seated row", "cable low seated row"],
    "Single Arm Cable Row": ["cable one arm seated row", "cable one arm bent over row"],
    "Barbell Biceps Curl": ["barbell curl"],
    "Standing Dumbbell Biceps Curl": ["dumbbell biceps curl", "dumbbell standing biceps curl"],
    "Dumbbell Hammer Curl": ["dumbbell hammer curl"],
    "Leg Press": ["sled 45 leg press", "lever leg press"],
    "Single-Leg Press": ["sled one leg press", "single leg press"],
    "Leg Curl": ["lever lying leg curl", "lever seated leg curl"],
    "Weighted Leg Extensions": ["lever leg extension"],
    "Seated Calf Extension": ["lever seated calf raise"],
    "Hip Adduction": ["lever seated hip adduction"],
    "Hip Abduction": ["lever seated hip abduction"],
    "Glute Bridge": ["barbell glute bridge", "barbell hip thrust"],
    "Glute Kickback": ["cable kickback", "cable standing hip extension"],
    "Seated Tibialis Raise machine": ["tibialis raise", "dumbbell seated tibialis raise"],
    "Weighted Crunch": ["weighted crunch", "cable kneeling crunch"],
    "Knee To Chest": ["lying knee raise", "seated knee tuck"],
    "Plank": ["front plank", "plank"],
    "Standing Side Crunch": ["standing lateral crunch", "side bend"],
}

EQUIPMENT_WORDS = ("smith", "barbell", "dumbbell", "cable", "lever", "sled", "band", "kettlebell", "machine", "assisted", "weighted")
STOP_WORDS = {"the", "a", "with", "on", "of", "and", "machine"}
GENERIC_WORDS = {"seated", "standing", "lying", "45", "v", "bar", "grip"}


# ------------------------------------------------------------------ HTTP
def _get(url: str, binary: bool = False) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        if binary:
            data = resp.read(MAX_GIF_BYTES + 1)
            if len(data) > MAX_GIF_BYTES:
                raise ValueError("GIF too large")
            return data, resp.headers.get("Content-Type") or "image/gif"
        return json.loads(resp.read().decode("utf-8"))


def _items(payload: Any) -> List[Dict[str, Any]]:
    """The API wraps results as {success, data: [...]} (or data: {...}); be lenient."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if isinstance(data.get("exercises"), list):
                return data["exercises"]
            if data.get("exerciseId") or data.get("id"):
                return [data]
    return []


def _normalize(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "external_id": str(item.get("exerciseId") or item.get("id") or ""),
        "name": (item.get("name") or "").strip(),
        "gif_url": item.get("gifUrl") or item.get("gif_url") or item.get("imageUrl"),
        "target_muscles": item.get("targetMuscles") or ([item["target"]] if item.get("target") else []),
        "secondary_muscles": item.get("secondaryMuscles") or [],
        "equipments": item.get("equipments") or ([item["equipment"]] if item.get("equipment") else []),
        "body_parts": item.get("bodyParts") or ([item["bodyPart"]] if item.get("bodyPart") else []),
        "instructions": item.get("instructions") or [],
    }


def search(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    url = f"{BASE_URL}/api/v1/exercises/search?" + urllib.parse.urlencode({"q": query, "limit": limit})
    out = [_normalize(i) for i in _items(_get(url))]
    return [o for o in out if o["external_id"] and o["gif_url"]]


def get_by_id(external_id: str) -> Optional[Dict[str, Any]]:
    url = f"{BASE_URL}/api/v1/exercises/{urllib.parse.quote(external_id)}"
    items = [_normalize(i) for i in _items(_get(url))]
    return items[0] if items else None


# ------------------------------------------------------------------ matching
def _tokens(text: str) -> List[str]:
    t = re.sub(r"[^a-z0-9 ]", " ", (text or "").lower().replace("-", " "))
    return [w for w in t.split() if w and w not in STOP_WORDS]


def score_match(our_name: str, candidate_name: str, query: str = "") -> float:
    """0..1 similarity between our exercise name (+ hint query) and an ExerciseDB name."""
    ours = set(_tokens(our_name)) | set(_tokens(query))
    theirs = set(_tokens(candidate_name))
    if not ours or not theirs:
        return 0.0
    overlap = len(ours & theirs) / len(theirs)
    coverage = len(set(_tokens(query or our_name)) & theirs) / max(len(set(_tokens(query or our_name))), 1)
    score = 0.55 * coverage + 0.45 * overlap
    # equipment words must agree (smith vs barbell vs dumbbell...)
    our_eq = {w for w in ours if w in EQUIPMENT_WORDS}
    their_eq = {w for w in theirs if w in EQUIPMENT_WORDS}
    if their_eq and our_eq and not (our_eq & their_eq):
        score -= 0.25
    if query and candidate_name.lower().strip() == query.lower().strip():
        score += 0.3
    # The movement words (not equipment/position) of the search must be in the candidate:
    # "lever seated calf raise" must not match "lever seated fly".
    core = {w for w in _tokens(query or our_name) if w not in EQUIPMENT_WORDS and w not in GENERIC_WORDS}
    if core and len(core & theirs) / len(core) < 0.75:
        return 0.0
    return round(max(0.0, min(score, 1.0)), 3)


def find_best(our_name: str) -> Tuple[Optional[Dict[str, Any]], float, List[Dict[str, Any]]]:
    queries = QUERY_HINTS.get(our_name, []) + [our_name]
    best, best_score, seen = None, 0.0, {}
    for q in queries:
        try:
            results = search(q, limit=10)
        except Exception as e:  # keep trying the other queries
            logger.warning(f"ExerciseDB search failed for '{q}': {e}")
            continue
        for r in results:
            s = score_match(our_name, r["name"], q)
            if r["external_id"] not in seen or seen[r["external_id"]][1] < s:
                seen[r["external_id"]] = (r, s)
            if s > best_score:
                best, best_score = r, s
        if best_score >= 0.9:
            break
    candidates = [c for c, _ in sorted(seen.values(), key=lambda x: -x[1])]
    return best, best_score, candidates


# ------------------------------------------------------------------ storage
def _store(row: ExerciseMedia, item: Dict[str, Any], score: Optional[float]) -> None:
    data, ctype = _get(item["gif_url"], binary=True)
    row.status = "OK"
    row.external_id = item["external_id"]
    row.external_name = item["name"]
    row.source_url = item["gif_url"]
    row.content_type = ctype if ctype.startswith("image/") else "image/gif"
    row.data = data
    row.target_muscles = json.dumps(item.get("target_muscles") or [])
    row.secondary_muscles = json.dumps(item.get("secondary_muscles") or [])
    row.equipments = json.dumps(item.get("equipments") or [])
    row.instructions = json.dumps(item.get("instructions") or [])
    row.match_score = score
    row.message = None
    row.updated_at = datetime.utcnow()


MIN_SCORE = 0.45


def ensure_media(db: Session, exercise: Exercise, force: bool = False) -> ExerciseMedia:
    """Looks up and downloads the GIF for one exercise (skips locked/fresh rows unless force)."""
    row = db.query(ExerciseMedia).filter(ExerciseMedia.exercise_id == exercise.id).first()
    if row is None:
        row = ExerciseMedia(exercise_id=exercise.id, status="PENDING")
        db.add(row)
    if row.locked and not force:
        return row
    if not force and row.status == "OK":
        return row
    try:
        best, score, _ = find_best(exercise.display_name)
        if best is None or score < MIN_SCORE:
            row.status = "NOT_FOUND"
            row.match_score = score
            row.message = f"No confident match (best: {best['name'] if best else 'none'}, score {score})"
            row.updated_at = datetime.utcnow()
        else:
            _store(row, best, score)
    except Exception as e:
        row.status = "ERROR"
        row.message = str(e)[:500]
        row.updated_at = datetime.utcnow()
        logger.warning(f"ExerciseDB media failed for {exercise.display_name}: {e}")
    db.commit()
    return row


def set_media_by_external_id(db: Session, exercise: Exercise, external_id: str) -> ExerciseMedia:
    """User picked a specific ExerciseDB exercise: download it and lock the choice."""
    item = get_by_id(external_id)
    if not item or not item.get("gif_url"):
        raise ValueError("ExerciseDB exercise not found")
    row = db.query(ExerciseMedia).filter(ExerciseMedia.exercise_id == exercise.id).first()
    if row is None:
        row = ExerciseMedia(exercise_id=exercise.id)
        db.add(row)
    _store(row, item, None)
    row.locked = True
    db.commit()
    return row


def fill_missing_media(db: Session, max_items: int = 8, time_budget_s: float = 20.0) -> Dict[str, Any]:
    """
    Called after each sync: finds exercises with no media yet (or a stale failed
    lookup) and fetches them, within a small time budget so the request stays fast.
    """
    started = time.monotonic()
    rows = {
        r.exercise_id: r
        for r in db.query(ExerciseMedia).options(defer(ExerciseMedia.data)).all()
    }
    now = datetime.utcnow()
    todo: List[Exercise] = []
    for ex in db.query(Exercise).order_by(Exercise.id.asc()).all():
        name = (ex.display_name or "").lower()
        if "unknown" in name:
            continue
        r = rows.get(ex.id)
        if r is None or r.status == "PENDING":
            todo.append(ex)
        elif r.status in ("NOT_FOUND", "ERROR") and not r.locked and (now - (r.updated_at or now)) > RETRY_AFTER:
            todo.append(ex)

    done, ok = 0, 0
    for ex in todo[:max_items]:
        if time.monotonic() - started > time_budget_s:
            break
        row = ensure_media(db, ex, force=True)
        done += 1
        ok += 1 if row.status == "OK" else 0
    return {"checked": done, "found": ok, "remaining": max(len(todo) - done, 0)}


# ------------------------------------------------------------------ read helpers
_version_cache: Dict[str, Any] = {"at": 0.0, "map": {}}


def media_versions(db: Session, max_age_s: float = 60.0) -> Dict[int, int]:
    """exercise_id -> version (timestamp) for exercises with a stored GIF. Cached ~1 min per process."""
    if time.monotonic() - _version_cache["at"] < max_age_s:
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
    _version_cache["at"] = 0.0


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
