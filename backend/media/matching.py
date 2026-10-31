"""
Name matching between our exercises (Garmin names) and the external catalogs
===========================================================================
Pure functions, no network or DB, so they are easy to test.

Score 0..1. The important rules:
- the movement words (curl, press, row, fly...) of our name must be in the candidate,
- equipment must agree (smith vs barbell vs dumbbell vs cable vs machine),
- incline/decline/reverse/single-arm... must agree in both directions,
- extra words in the candidate ("on exercise ball", "with arm blaster") lower the score.
"""

import re
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Our exercise -> exact catalog entry, checked by hand against the real catalogs
# (Oct 2026). These win over the automatic match. Keys are normalized names.
PINNED: Dict[str, Tuple[str, str]] = {
    "barbell bench press": ("exercisedb", "EIeI8Vf"),
    "barbell biceps curl": ("exercisedb", "25GPyDY"),        # barbell curl
    "body weight dip": ("exercisedb", "9WTm7dq"),            # chest dip (parallel bars)
    "cable lateral raise": ("exercisedb", "wEulIzp"),        # single-arm cable lateral raise (what Esteban does)
    "cable overhead triceps extension": ("exercisedb", "2IxROQ1"),  # rope attachment
    "dumbbell hammer curl": ("exercisedb", "2NpxjC1"),
    "dumbbell lateral raise": ("exercisedb", "DsgkuIt"),
    "face pull": ("exercisedb", "ZfyAGhK"),                  # cable standing rear delt row (with rope)
    "glute bridge": ("exercisedb", "qKBpF7I"),               # it's a hip thrust: closest GIF in the same style
    "glute kickback": ("exercisedb", "Kpajagk"),             # cable standing hip extension ("cable kickback" is triceps!)
    "hip abduction": ("exercisedb", "CHpahtl"),
    "hip adduction": ("exercisedb", "oHsrypV"),
    "seated hip adduction machine": ("exercisedb", "oHsrypV"),
    "incline dumbbell bench press": ("exercisedb", "B3Rxp6L"),
    "incline dumbbell flye": ("exercisedb", "ESOd5Pl"),
    "knee to chest": ("exercisedb", "weoDEpH"),              # captain's chair (same machine as our picture)
    "leg curl": ("exercisedb", "17lJ1kr"),                   # machine lying leg curl
    "leg press": ("exercisedb", "10Z2DXU"),                  # sled 45 leg press
    "military press": ("exercisedb", "Kyd9Rz5"),             # barbell standing military press
    "pec deck": ("exercisedb", "v3xmPAR"),                   # machine seated fly
    "plank": ("exercisedb", "VBAWRPG"),                      # weighted front plank (no plain plank; same style as the rest)
    "pull up": ("exercisedb", "lBDjFxJ"),
    "reverse grip pulldown": ("exercisedb", "ecpY0rH"),     # (AwAIlSo is the same, but its GIF is 404)
    "reverse pec deck": ("exercisedb", "myfUsKf"),           # machine seated reverse fly
    "seated calf extension": ("exercisedb", "bOOdeyc"),      # machine seated calf raise
    "single arm cable row": ("exercisedb", "OIFMAp1"),       # Hammer Strength single-arm high row
    "single leg press": ("exercisedb", "WWD6FzI"),          # (4H86mXM: dead GIF)
    "smith machine bench press": ("exercisedb", "trqKQv2"),
    "standing dumbbell biceps curl": ("exercisedb", "3s4NnTh"),
    "triceps pressdown": ("exercisedb", "3ZflifB"),          # cable pushdown
    "v grip cable row": ("exercisedb", "fUBheHs"),           # cable seated row (A3P4O0R: dead GIF)
    "weighted crunch": ("exercisedb", "s8nrDXF"),
    "weighted leg extensions": ("exercisedb", "my33uHU"),    # machine leg extension
    # the same exercises under their corrected names (rules.CANONICAL)
    "barbell back squat": ("exercisedb", "qXTaZnJ"),
    "barbell hip thrust": ("exercisedb", "qKBpF7I"),
    "barbell hip thrust with bench": ("exercisedb", "qKBpF7I"),
    "barbell hip thrust on floor": ("exercisedb", "qKBpF7I"),
    "dumbbell side lunge": ("exercisedb", "GWoKnIm"),
    "dumbbell lunge": ("exercisedb", "RRWFUcw"),
    "dumbbell step up": ("exercisedb", "aXtJhlg"),
    "captain's chair knee raise": ("exercisedb", "weoDEpH"),
    "seated calf raise": ("exercisedb", "bOOdeyc"),
    # Garmin names Esteban used for other exercises:
    "barbell siff squat": ("exercisedb", "qXTaZnJ"),         # barbell back squat
    "goblet squat": ("exercisedb", "GWoKnIm"),               # lateral / cossack squat holding a weight
    "dumbbell split squat": ("exercisedb", "RRWFUcw"),       # dumbbell lunge
    "step climb": ("exercisedb", "aXtJhlg"),                 # dumbbell step-up
    # "seated tibialis raise machine": nothing close in either catalog -> keeps our own picture
}

STOP = {"the", "a", "an", "with", "on", "of", "and", "to", "for", "attachment", "exercise"}

# word -> canonical word
SYNONYMS = {
    "pulldown": "pull down", "pulldowns": "pull down", "pressdown": "pushdown", "pressdowns": "pushdown", "pushdowns": "pushdown",
    "flye": "fly", "flyes": "fly", "flys": "fly", "flies": "fly",
    "lever": "machine", "leverage": "machine",
    "dumbbells": "dumbbell", "db": "dumbbell",
    "barbells": "barbell", "bb": "barbell",
    "ez": "ezbar", "ezbar": "ezbar",
    "curls": "curl", "raises": "raise", "presses": "press", "rows": "row", "extensions": "extension",
    "crunches": "crunch", "dips": "dip", "squats": "squat", "lunges": "lunge", "pulldowns": "pulldown",
    "kickbacks": "kickback", "shrugs": "shrug", "thrusts": "thrust", "bridges": "bridge",
    "pullup": "pull up", "pullups": "pull up", "chinup": "chin up", "chinups": "chin up",
    "pushup": "push up", "pushups": "push up", "situp": "sit up", "situps": "sit up",
    "bodyweight": "bodyweight", "underhand": "reverse", "supinated": "reverse",
    "one": "single", "unilateral": "single",
    "°": "", "45°": "45",
}

PHRASES = [
    (r"\bbody ?weight\b", "bodyweight"),
    (r"\bsmith machine\b", "smith"),
    (r"\bez[- ]?bar\b", "ezbar"),
    (r"\breverse[- ]grip\b", "reverse"),
    (r"\bv[- ]?(grip|bar)\b", "vbar"),
    (r"\bpec deck\b", "machine fly"),
    (r"\bcalf extensions?\b", "calf raise"),
    (r"\bone[- ]arm\b", "single arm"),
    (r"\bone[- ]leg\b", "single leg"),
    (r"\bstability ball\b", "ball"),
    (r"\bexercise ball\b", "ball"),
]

EQUIPMENT = {
    "barbell", "dumbbell", "cable", "machine", "smith", "band", "kettlebell", "ezbar",
    "sled", "bodyweight", "weighted", "ball", "bosu", "suspension", "trap", "landmine", "rope",
    "medicine", "roller", "towel", "assisted",
}
# equipment words that mean the same thing for matching purposes
EQUIPMENT_GROUP = {"sled": "machine", "assisted": "machine", "resistance": "band"}
# "weighted" just means "with load" in Garmin names: it never conflicts with other equipment
NEUTRAL_EQUIPMENT = {"weighted"}
# equipment the user would have named if they used it
SPECIAL_EQUIPMENT = {"band", "kettlebell", "ball", "bosu", "suspension", "trap", "landmine", "medicine", "roller", "towel"}
# extra equipment in the candidate that costs nothing (it's the default way to do most moves)
FREE_EXTRA = {"machine", "bodyweight"}
# positions / descriptors / muscle names that don't change the movement much
SOFT = {"seated", "standing", "lying", "grip", "bar", "45", "degrees", "high", "low", "pulley",
        "biceps", "triceps", "lat", "vbar", "attachment", "bent", "over"}
# variants that DO change the exercise: must agree in both directions
VARIANTS = {"incline", "decline", "reverse", "single", "alternate", "alternating", "close", "wide",
            "narrow", "kneeling", "twist", "twisting", "jump", "behind", "neck", "rear", "front", "side", "hammer",
            "upright"}
KEEP_S = {"biceps", "triceps", "press", "abs", "cross", "across", "glutes", "lats", "delts", "obliques"}


def _singular(w: str) -> str:
    if len(w) > 4 and w.endswith("s") and w not in KEEP_S and not w.endswith("ss"):
        return w[:-1]
    return w


def normalize(text: str) -> List[str]:
    t = (text or "").lower()
    for pat, rep in PHRASES:
        t = re.sub(pat, rep, t)
    t = re.sub(r"[^a-z0-9 ]", " ", t.replace("-", " ").replace("_", " "))
    out: List[str] = []
    for w in t.split():
        w = SYNONYMS.get(w, w)
        for part in w.split():
            part = _singular(part)
            if part and part not in STOP:
                out.append(part)
    return out


def norm_key(text: str) -> str:
    return " ".join((text or "").lower().replace("-", " ").replace("_", " ").split())


def _equipment(tokens: Iterable[str]) -> Set[str]:
    out = set()
    for w in tokens:
        w = EQUIPMENT_GROUP.get(w, w)
        if w in EQUIPMENT:
            out.add(w)
    return out


def score(ours: str, candidate: str, candidate_equipment: str = "") -> float:
    """1.0 = same exercise. Below ~0.75 it's probably a different variation."""
    os_ = set(normalize(ours))
    cs = set(normalize(candidate))
    if not os_ or not cs:
        return 0.0
    if os_ == cs:
        return 1.0

    o_eq = _equipment(os_)
    c_eq = _equipment(cs) | _equipment(normalize(candidate_equipment))

    core = {w for w in os_ if w not in EQUIPMENT and w not in SOFT and w not in VARIANTS}
    if core and not core <= cs:
        return 0.0  # a movement word is missing: "leg curl" vs "leg extension"

    s = 1.0
    # equipment
    o_hard, c_hard = o_eq - NEUTRAL_EQUIPMENT, c_eq - NEUTRAL_EQUIPMENT
    if o_hard and c_hard and not (o_hard & c_hard):
        s -= 0.45  # smith vs barbell, dumbbell vs cable...
    if not o_hard and (c_hard & SPECIAL_EQUIPMENT):
        s -= 0.25  # we didn't say band/kettlebell/ball, the candidate needs one
    # variants must agree both ways (incline vs flat, single-arm vs both...)
    s -= 0.3 * len((os_ & VARIANTS) ^ (cs & VARIANTS))
    # extra words in the candidate
    for w in cs - os_:
        if w in VARIANTS:
            continue  # already counted
        if EQUIPMENT_GROUP.get(w, w) in EQUIPMENT:
            s -= 0.0 if EQUIPMENT_GROUP.get(w, w) in FREE_EXTRA or w in c_eq & o_eq else 0.06
        elif w in SOFT:
            s -= 0.05
        else:
            s -= 0.10
    # our soft/equipment words the candidate doesn't mention
    for w in os_ - cs:
        if w in VARIANTS or w in core:
            continue
        if EQUIPMENT_GROUP.get(w, w) in c_eq:
            continue  # said by the catalog's equipment field
        s -= 0.05
    return round(max(0.0, min(s, 1.0)), 3)


def rank(ours: str, rows: Sequence[Tuple[str, str, str]], limit: int = 10) -> List[Tuple[float, Tuple[str, str, str]]]:
    """rows: (external_id, name, equipment). Returns [(score, row)] best first."""
    scored = [(score(ours, r[1], r[2] or ""), r) for r in rows]
    scored = [x for x in scored if x[0] > 0]
    # tie-break: shorter names are the "plain" version of the exercise
    scored.sort(key=lambda x: (-x[0], len(x[1][1])))
    return scored[:limit]


def search_score(query: str, candidate: str) -> float:
    """Looser score for the manual picker: any overlap counts, more overlap ranks higher."""
    q, c = set(normalize(query)), set(normalize(candidate))
    if not q or not c:
        return 0.0
    inter = len(q & c)
    if inter == 0:
        return 0.0
    return inter / len(q) + 0.3 * inter / len(c)


def pinned_for(display_name: str) -> Optional[Tuple[str, str]]:
    return PINNED.get(norm_key(display_name))
