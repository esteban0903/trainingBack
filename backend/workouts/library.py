"""
Garmin exercise library
=======================
Every strength exercise Garmin knows (1527, vendored in garmin_exercises.json) so a routine can be built
by searching: in Spanish or English, filtered by muscle group. Each one is matched ahead of time against
the demo catalog (GarminExerciseMatch); the animation itself is only downloaded when the exercise is added.
"""

import json
import re
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.models import GarminExerciseMatch
from ..media.matching import EQUIPMENT, SOFT, VARIANTS, normalize, search_score

APPROX_MIN = 0.55  # below the strict 0.75: "similar movement", shown as approximate

GROUPS = ["Chest", "Back", "Shoulders", "Biceps", "Triceps", "Legs", "Glutes", "Abs", "Cardio", "Full body"]

CATEGORY_GROUP = {
    "BENCH_PRESS": "Chest", "FLYE": "Chest", "PUSH_UP": "Chest",
    "PULL_UP": "Back", "ROW": "Back", "DEADLIFT": "Back", "HYPEREXTENSION": "Back",
    "SHOULDER_PRESS": "Shoulders", "LATERAL_RAISE": "Shoulders", "SHOULDER_STABILITY": "Shoulders", "SHRUG": "Shoulders",
    "CURL": "Biceps", "TRICEPS_EXTENSION": "Triceps",
    "SQUAT": "Legs", "LUNGE": "Legs", "LEG_CURL": "Legs", "CALF_RAISE": "Legs",
    "HIP_RAISE": "Glutes", "HIP_STABILITY": "Glutes", "HIP_SWING": "Glutes",
    "CORE": "Abs", "CRUNCH": "Abs", "SIT_UP": "Abs", "PLANK": "Abs", "LEG_RAISE": "Abs", "CHOP": "Abs",
    "CARDIO": "Cardio", "RUN": "Cardio", "RUN_INDOOR": "Cardio", "BIKE_OUTDOOR": "Cardio", "INDOOR_BIKE": "Cardio",
    "ELLIPTICAL": "Cardio", "STAIR_STEPPER": "Cardio", "FLOOR_CLIMB": "Cardio", "LADDER": "Cardio",
}
# categories that mix muscles (bands, suspension, olympic...): decide by the name
NAME_RULES: List[Tuple[str, str]] = [
    (r"tricep|skull|dip\b|kickback", "Triceps"), (r"bicep|curl", "Biceps"),
    (r"glute|hip thrust|hip raise|bridge|donkey|clam|abduct|adduct", "Glutes"),
    (r"squat|lunge|leg |calf|step up|deadlift", "Legs"),
    (r"chest|bench|fly|flye|push up|pushup", "Chest"),
    (r"row|pull up|pulldown|lat |chin up|back ext", "Back"),
    (r"shoulder|lateral raise|front raise|overhead|press|shrug|face pull|upright", "Shoulders"),
    (r"crunch|plank|twist|ab |sit up|core|chop|bicycle", "Abs"),
]
NAME_OVERRIDE = [(r"face pull|reverse fly|reverse flye|rear delt|rear lateral", "Shoulders")]


def _group_for(name: str, category: str) -> str:
    n = name.lower()
    for pat, g in NAME_OVERRIDE:
        if re.search(pat, n):
            return g
    g = CATEGORY_GROUP.get(category)
    if g:
        return g
    for pat, grp in NAME_RULES:
        if re.search(pat, n + " "):
            return grp
    return "Full body"


def key_of(category: str, exercise: str) -> str:
    return f"{category}|{exercise}"


@lru_cache(maxsize=1)
def all_exercises() -> List[Dict[str, Any]]:
    path = Path(__file__).with_name("garmin_exercises.json")
    rows = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for name, cat, ex in rows:
        out.append({
            "key": key_of(cat, ex), "name": name, "category": cat, "exercise": ex,
            "group": _group_for(name, cat), "_tokens": set(normalize(name)),
        })
    return out


@lru_cache(maxsize=1)
def by_key() -> Dict[str, Dict[str, Any]]:
    return {e["key"]: e for e in all_exercises()}


# ------------------------------------------------------------------ Spanish -> English
def _ascii(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in t if not unicodedata.combining(c)).lower()


PHRASES_ES = [
    (r"peso muerto", "deadlift"), (r"press (de )?banca", "bench press"), (r"press (de )?pecho", "chest press"),
    (r"empuje de cadera", "hip thrust"), (r"patada (de )?gluteo", "glute kickback"), (r"elevacion(es)? laterales?", "lateral raise"),
    (r"elevacion(es)? frontales?", "front raise"), (r"press militar", "military press"), (r"press (de )?hombros?", "shoulder press"),
    (r"press arnold", "arnold press"), (r"jalon (al )?pecho", "lat pulldown"), (r"jalon", "pulldown"),
    (r"remo (con )?barra", "barbell row"), (r"pull ?over", "pullover"), (r"extension(es)? de (pierna|cuadriceps)", "leg extension"),
    (r"curl (de )?(pierna|femoral)", "leg curl"), (r"prensa( de piernas?)?", "leg press"), (r"pantorrillas?", "calf"),
    (r"abdominales?", "crunch"), (r"press frances", "skull crusher"), (r"patada (de )?triceps", "triceps kickback"),
]
WORDS_ES = {
    "sentadilla": "squat", "sentadillas": "squat", "zancada": "lunge", "zancadas": "lunge", "estocada": "lunge", "estocadas": "lunge",
    "remo": "row", "dominada": "pull up", "dominadas": "pull up", "barra": "barbell", "mancuerna": "dumbbell", "mancuernas": "dumbbell",
    "polea": "cable", "cable": "cable", "maquina": "machine", "inclinado": "incline", "inclinada": "incline", "declinado": "decline",
    "declinada": "decline", "apertura": "fly", "aperturas": "fly", "cruce": "crossover", "cruces": "crossover", "martillo": "hammer",
    "encogimiento": "shrug", "encogimientos": "shrug", "puente": "bridge", "plancha": "plank", "fondos": "dip", "fondo": "dip",
    "flexion": "push up", "flexiones": "push up", "extension": "extension", "extensiones": "extension", "gemelo": "calf", "gemelos": "calf",
    "abduccion": "abduction", "aduccion": "adduction", "unilateral": "single", "una": "single", "sentado": "seated", "sentada": "seated",
    "parado": "standing", "de pie": "standing", "acostado": "lying", "banco": "bench", "cuerda": "rope", "banda": "band",
    "liga": "band", "pesa": "dumbbell", "pesas": "dumbbell", "rusa": "kettlebell", "trasnuca": "behind neck", "agarre": "grip",
    "cerrado": "close", "ancho": "wide", "inverso": "reverse", "inversa": "reverse", "frontal": "front", "lateral": "lateral",
    "levantamiento": "lift", "salto": "jump", "saltos": "jump", "escalon": "step up", "escalones": "step up", "cadera": "hip",
    "rodilla": "knee", "rodillas": "knee", "elevacion": "raise", "elevaciones": "raise", "giro": "twist", "rotacion": "twist",
    "press": "press", "curl": "curl", "con": "", "de": "", "del": "", "la": "", "el": "", "en": "", "y": "",
}
GROUP_WORDS = {
    "pecho": "Chest", "pectoral": "Chest", "espalda": "Back", "dorsal": "Back", "dorsales": "Back", "hombro": "Shoulders",
    "hombros": "Shoulders", "deltoides": "Shoulders", "biceps": "Biceps", "triceps": "Triceps", "pierna": "Legs", "piernas": "Legs",
    "cuadriceps": "Legs", "femoral": "Legs", "gluteo": "Glutes", "gluteos": "Glutes", "abdomen": "Abs", "core": "Abs", "abs": "Abs",
}


# common gym names -> how Garmin calls them (any of these variants is searched too)
ALIASES: List[Tuple[str, List[str]]] = [
    (r"hip thrust", ["hip thrust", "hip raise", "glute bridge"]),
    (r"lat pull ?down|pull ?down", ["lat pull down", "pull down"]),
    (r"pec deck|machine fly|contractora", ["fly", "cable crossover"]),
    (r"cable crossover|crossover", ["cable crossover", "cable fly", "fly"]),
    (r"rdl|stiff|romanian deadlift", ["romanian deadlift", "stiff leg deadlift"]),
    (r"skull crusher", ["lying triceps extension"]),
    (r"pushdown|pressdown", ["triceps pressdown", "pushdown", "triceps extension"]),
    (r"abductor|hip abduction", ["hip abduction", "abduction"]),
    (r"adductor|hip adduction", ["hip adduction", "adduction"]),
    (r"goblet squat", ["goblet squat", "squat"]),
    (r"calf raise|calf", ["calf raise"]),
    (r"chin up|pull up", ["pull up", "chin up"]),
    (r"kickback", ["glute kickback", "donkey kick", "kickback"]),
    (r"hyperextension|back extension", ["back extension", "hyperextension"]),
    (r"chest press", ["chest press", "bench press"]),
    (r"hack squat", ["hack squat", "squat"]),
    (r"leg press", ["leg press", "sled leg press"]),
    (r"crunch", ["crunch", "weighted crunch"]),
    (r"military press|overhead press", ["shoulder press", "overhead press", "military press"]),
    (r"upright row", ["upright row"]),
    (r"preacher", ["preacher curl"]),
]


def query_variants(en: str) -> List[str]:
    out = [en]
    for pat, alts in ALIASES:
        m = re.search(pat, en)
        if m:
            out += [(en[:m.start()] + a + en[m.end():]).strip() for a in alts]
    return out


def translate_query(q: str) -> Tuple[str, Optional[str]]:
    """Spanish (or English) query -> (english words, muscle group hinted by the query)."""
    t = _ascii(q)
    for pat, rep in PHRASES_ES:
        t = re.sub(pat, rep, t)
    hint = None
    out: List[str] = []
    for w in re.findall(r"[a-z0-9]+", t):
        if w in GROUP_WORDS and hint is None:
            hint = GROUP_WORDS[w]
            continue
        out.append(WORDS_ES.get(w, w))
    return " ".join(x for x in out if x).strip(), hint


# ------------------------------------------------------------------ search
def search(db: Session, q: str = "", group: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
    en, hint = translate_query(q)
    group = group if group in GROUPS else None
    want = group or hint
    variants = query_variants(en) if en else []
    matches = {m.garmin_key: m for m in db.query(GarminExerciseMatch).all()}
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for e in all_exercises():
        if group and e["group"] != group:
            continue
        if en:
            s = max(search_score(v, e["name"]) for v in variants)
            if s <= 0:
                continue
            if hint and not group and e["group"] == hint:
                s += 0.4
        else:
            s = 1.0 if (not want or e["group"] == want) else 0.0
            if s <= 0:
                continue
        m = matches.get(e["key"])
        if m is not None and m.source:
            s += 0.12  # we have a demo for it
        scored.append((s - len(e["name"]) / 1000.0, e))
    scored.sort(key=lambda x: -x[0])
    out = []
    for _, e in scored[:limit]:
        m = matches.get(e["key"])
        out.append({
            "key": e["key"], "name": e["name"], "category": e["category"], "exercise": e["exercise"], "group": e["group"],
            "has_media": bool(m and m.source), "media_name": m.media_name if m and m.source else None,
            "approx": bool(m and m.source and m.how == "approx"),
        })
    return out


# ------------------------------------------------------------------ matching (resumable, time boxed)
def match_status(db: Session) -> Dict[str, int]:
    total = len(all_exercises())
    done = db.query(GarminExerciseMatch).count()
    found = db.query(GarminExerciseMatch).filter(GarminExerciseMatch.source.isnot(None)).count()
    return {"total": total, "done": done, "with_media": found, "remaining": max(0, total - done)}


def compute_matches(db: Session, budget_s: float = 8.0, reset: bool = False) -> Dict[str, int]:
    from ..media.service import catalog_status

    if reset:
        db.query(GarminExerciseMatch).delete()
        db.commit()
    if not catalog_status(db)["ready"]:
        return {**match_status(db), "catalog_ready": 0}
    done = {k for (k,) in db.query(GarminExerciseMatch.garmin_key).all()}
    start = time.monotonic()
    batch = 0
    for e in all_exercises():
        if e["key"] in done:
            continue
        if time.monotonic() - start > budget_s:
            break
        entry, score, how = best_match(db, e["name"])
        db.add(GarminExerciseMatch(
            garmin_key=e["key"],
            source=entry.source if entry is not None else None,
            external_id=entry.external_id if entry is not None else None,
            media_name=entry.name if entry is not None else None,
            score=float(score) if score else None,
            how=how,
        ))
        batch += 1
        if batch % 25 == 0:
            db.commit()
    db.commit()
    return {**match_status(db), "catalog_ready": 1}


@lru_cache(maxsize=None)
def _tokens(text: str) -> frozenset:
    return frozenset(normalize(text))


def best_match(db: Session, name: str):
    """(catalog entry or None, score, how): strict matcher first, then a looser 'approx' pass (similar movement)."""
    from ..media.matching import rank
    from ..media.service import _catalog_entry, _catalog_rows, find_best

    entry, score, how = find_best(db, name)
    if entry is not None:
        return entry, score, how
    rows = _catalog_rows(db)
    best = None
    core = {w for w in _tokens(name) if w not in EQUIPMENT and w not in SOFT and w not in VARIANTS}
    for src, bonus in (("exercisedb", 0.05), ("freedb", 0.0)):
        # only entries that share a movement word are worth scoring (keeps this fast)
        cands = [r for r in rows.get(src, []) if core & _tokens(r[1])]
        for sc, row in rank(name, cands, 1):
            if sc >= APPROX_MIN and (best is None or sc + bonus > best[0]):
                best = (sc + bonus, src, row[0], sc)
    if best:
        e = _catalog_entry(db, best[1], best[2])
        if e is not None:
            return e, best[3], "approx"
    return None, score, "none"


def stored_match(db: Session, key: str) -> Optional[GarminExerciseMatch]:
    m = db.get(GarminExerciseMatch, key)
    return m if m is not None and m.source else None
