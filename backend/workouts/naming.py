"""
Workout Naming & Split Classification
=====================================
Garmin activity names are typed by hand on the watch/phone ("Pecho + triceps",
"Pierna ( fuerza)", "Bogotá, D.C. - fartlek"...). This module turns them into
a stable split key (chest, legs, back, glutes, shoulders...) and a clean
English display name, while the raw name is kept in Activity.original_name.
"""

import re
import unicodedata
from typing import Dict, Iterable, List, Optional, Tuple

# The weekly gym rotation, in the usual order (Mon -> Fri).
GYM_SPLITS: List[Dict[str, str]] = [
    {"key": "chest", "label": "Chest & Triceps", "short": "Chest", "emoji": "🏋️"},
    {"key": "legs", "label": "Leg Day", "short": "Legs", "emoji": "🦵"},
    {"key": "back", "label": "Back & Biceps", "short": "Back", "emoji": "🧗"},
    {"key": "glutes", "label": "Glute Day", "short": "Glutes", "emoji": "🍑"},
    {"key": "shoulders", "label": "Shoulders & Arms", "short": "Shoulders", "emoji": "💪"},
]

OTHER_SPLITS: List[Dict[str, str]] = [
    {"key": "upper", "label": "Upper Body", "short": "Upper", "emoji": "⚡"},
    {"key": "recovery", "label": "Recovery Session", "short": "Recovery", "emoji": "🩹"},
    {"key": "extra", "label": "Refuerzo", "short": "Refuerzo", "emoji": "➕"},
]

SPLIT_BY_KEY: Dict[str, Dict[str, str]] = {s["key"]: s for s in GYM_SPLITS + OTHER_SPLITS}
DEFAULT_ROTATION: List[str] = [s["key"] for s in GYM_SPLITS]


def _norm(text: Optional[str]) -> str:
    """Lowercase + strip accents so 'Glúteo' == 'gluteo'."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c))
    return t.lower().strip()


# Order matters: the first matching rule wins ("Pecho + triceps" -> chest, not triceps).
_SPLIT_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("recovery", ("tibial", "recuper", "recovery", "rehab", "terapia", "therapy", "fisio", "physio")),
    ("upper", ("tren superior", "upper", "full body", "cuerpo completo")),
    ("chest", ("pecho", "chest", "pectoral", "push day", "bench")),
    ("glutes", ("gluteo", "glute", "booty", "hip thrust")),
    ("back", ("espalda", "back", "dorsal", "pull day", "jalon")),
    ("shoulders", ("hombro", "shoulder", "deltoid", "delts")),
    ("legs", ("pierna", "leg", "cuadricep", "quad", "femoral", "lower body", "tren inferior")),
]


def classify_split_from_name(name: Optional[str]) -> Optional[str]:
    n = _norm(name)
    if not n:
        return None
    if "refuerzo" in n:  # the reinforcement session the app builds
        return "extra"
    hits = [key for key, words in _SPLIT_KEYWORDS if any(w in n for w in words)]
    if not hits:
        return None
    if hits[0] in ("recovery", "upper"):
        return hits[0]
    return combo_key(hits) if len(hits) > 1 else hits[0]  # "Pecho + Espalda" -> chest+back


# ---------------- Combined days (two splits in one session) ----------------

COMBO_SEP = "+"
MAX_PARTS = 2


def parts_of(key: Optional[str]) -> List[str]:
    """'chest+back' -> ['chest', 'back']; a single split -> [split]; None -> []."""
    return [p for p in (key or "").split(COMBO_SEP) if p]


def combo_key(parts: Iterable[str]) -> Optional[str]:
    """Canonical key of one or two gym splits (usual order: chest, legs, back, glutes, shoulders)."""
    parts = list(parts)
    if "extra" in parts:
        return "extra"
    wanted = {p for p in parts if p in DEFAULT_ROTATION}
    ordered = [k for k in DEFAULT_ROTATION if k in wanted][:MAX_PARTS]
    return COMBO_SEP.join(ordered) if ordered else None


def meta_for(key: Optional[str]) -> Optional[Dict[str, str]]:
    """label / short / emoji of a split or of a combined day."""
    parts = parts_of(key)
    if not parts or any(p not in SPLIT_BY_KEY for p in parts):
        return None
    if len(parts) == 1:
        return SPLIT_BY_KEY[parts[0]]
    metas = [SPLIT_BY_KEY[p] for p in parts]
    return {"key": key, "label": " + ".join(m["label"] for m in metas), "short": " + ".join(m["short"] for m in metas),
            "emoji": "".join(m["emoji"] for m in metas)}


def classify_split_from_exercises(exercises: Iterable[Tuple[str, str]]) -> Optional[str]:
    """
    Fallback when the name says nothing (e.g. Garmin's default "Strength").
    exercises: iterable of (display_name, muscle_group).
    """
    counts: Dict[str, int] = {}
    glute_words = ("glute", "hip abduction", "kickback", "single-leg press")
    for display_name, group in exercises:
        dn = _norm(display_name)
        g = _norm(group)
        if any(w in dn for w in glute_words):
            key = "glutes"
        elif g in ("chest", "pecho", "triceps"):
            key = "chest"
        elif g in ("back", "espalda", "biceps"):
            key = "back"
        elif g in ("legs", "pierna"):
            key = "legs"
        elif g in ("shoulders", "hombro"):
            key = "shoulders"
        else:
            continue
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def pretty_strength_name(split: Optional[str], original: Optional[str]) -> str:
    if split == "recovery":
        n = _norm(original)
        if "tibial" in n:
            return "Tibialis Recovery"
        return "Recovery Session"
    meta = meta_for(split)
    if meta:
        return meta["label"]
    return (original or "Strength Session").strip() or "Strength Session"


# ---------------- Running names ----------------

_DAY_WORDS = {
    "lunes": "Monday", "martes": "Tuesday", "miercoles": "Wednesday", "jueves": "Thursday",
    "viernes": "Friday", "sabado": "Saturday", "domingo": "Sunday",
}

_LOCATION_PREFIX = re.compile(r"^[^-]*?,\s*[a-z]\.?\s*[a-z]?\.?\s*(-\s*)?", re.IGNORECASE)


def pretty_running_name(original: Optional[str], activity_type_key: str = "") -> Tuple[str, str]:
    """
    Returns (display_name, split) for cardio activities.
    'Bogotá, D.C. - 200-400-600'  -> ('Intervals 200-400-600', 'run')
    'Bogotá, D.C. - Training domingo' -> ('Sunday Training', 'run')
    'Bogotá, D.C. Caminar' -> ('Walk', 'walk')
    """
    raw = (original or "").strip()
    n = _norm(raw)
    is_walk = "walk" in (activity_type_key or "") or "caminar" in n or "caminata" in n

    if " - " in raw:
        rest = raw.split(" - ", 1)[1].strip()
    else:
        rest = _LOCATION_PREFIX.sub("", raw).strip() if "," in raw else raw
    rn = _norm(rest)

    if is_walk:
        return ("Walk", "walk")
    if not rn or rn in ("carrera", "running", "run", "correr", "carrera en cinta"):
        return ("Easy Run", "run")
    # Garmin default names: "<City> Carrera" / "<City> Running"
    if " - " not in raw and re.search(r"(^|\s)(carrera|running|correr)$", rn) and len(rn.split()) <= 4:
        return ("Easy Run", "run")

    day = next((en for es, en in _DAY_WORDS.items() if es in rn), None)
    if re.search(r"\d+\s*x\s*\d+|\d{3}\s*-\s*\d{3}", rn):
        clean = re.sub(r"\s*x\s*", "×", rest)
        return (f"Intervals {clean}", "run")
    if "fartlek" in rn:
        return ("Fartlek", "run")
    if "pre carrera" in rn or "precarrera" in rn:
        return ("Pre-Race Shakeout", "run")
    if re.fullmatch(r"\d+\s*min", rn):
        return (f"{rest} Run", "run")
    if "sesion de entrenamiento" in rn or rn == "entrenamiento" or rn == "training":
        return ("Run Training", "run")
    if day and ("training" in rn or "entrenamiento" in rn):
        return (f"{day} Training", "run")
    if day:
        return (f"{day} Session", "run")
    if "largo" in rn or "long" in rn:
        return ("Long Run", "run")
    if "tempo" in rn:
        return ("Tempo Run", "run")
    # Unknown free text: keep it, just capitalise the first letter.
    return (rest[:1].upper() + rest[1:], "run")


def resolve_activity_naming(
    original_name: Optional[str],
    activity_type: str,
    raw_type_key: str = "",
    exercises: Optional[Iterable[Tuple[str, str]]] = None,
) -> Tuple[str, Optional[str]]:
    """Single entry point used at sync time and by the data migration."""
    if activity_type == "STRENGTH_TRAINING":
        split = classify_split_from_name(original_name)
        if split is None and exercises is not None:
            split = classify_split_from_exercises(exercises)
        return (pretty_strength_name(split, original_name), split)
    if activity_type == "RUNNING" or "walk" in (raw_type_key or ""):
        return pretty_running_name(original_name, raw_type_key)
    return ((original_name or "Activity").strip(), None)


def split_meta(key: Optional[str]) -> Optional[Dict[str, str]]:
    return meta_for(key) if key else None
