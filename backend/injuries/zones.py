"""
Body zones and how much each exercise loads them
================================================
Each zone (e.g. "lower biceps / elbow crease") says how hard every *movement
pattern* hits it: 3 = loads it directly, 2 = clearly involved, 1 = a little.
Exercises are mapped to movement patterns from their key/name, so new
exercises synced from Garmin are covered without touching this file.
"""

import re
from typing import Dict, List, Optional, Set

# ------------------------------------------------------------------ movement patterns
# (keyword in the exercise key, pattern). Order matters: the first leg/knee words win over "CURL"/"EXTENSION".
_KEYWORDS = [
    ("TIBIALIS", "tibialis"),
    ("CALF", "calf"),
    ("LEG_CURL", "knee_flex"),
    ("HAMSTRING_CURL", "knee_flex"),
    ("LEG_EXTENSION", "knee_ext"),
    ("ABDUCTION", "hip_abd"),
    ("ADDUCTION", "hip_add"),
    ("GLUTE_KICKBACK", "hip_ext"),
    ("GLUTE_BRIDGE", "hip_thrust"),
    ("HIP_THRUST", "hip_thrust"),
    ("DEADLIFT", "hinge"),
    ("ROMANIAN", "hinge"),
    ("RDL", "hinge"),
    ("GOOD_MORNING", "hinge"),
    ("HYPEREXTENSION", "hinge"),
    ("BACK_EXTENSION", "hinge"),
    ("LUNGE", "lunge"),
    ("SPLIT_SQUAT", "lunge"),
    ("STEP", "lunge"),
    ("SQUAT", "squat"),
    ("LEG_PRESS", "squat"),
    ("HACK", "squat"),
    ("PLANK", "core_static"),
    ("CRUNCH", "core_flex"),
    ("KNEE_TO_CHEST", "core_flex"),
    ("KNEE_RAISE", "core_flex"),
    ("LEG_RAISE", "core_flex"),
    ("SIT_UP", "core_flex"),
    ("PULL_UP", "pull_vertical"),
    ("CHIN", "pull_vertical"),
    ("PULLDOWN", "pull_vertical"),
    ("REVERSE_PEC_DECK", "rear_delt"),
    ("FACE_PULL", "rear_delt"),
    ("REAR_DELT", "rear_delt"),
    ("ROW", "pull_horizontal"),
    ("OVERHEAD_TRICEPS", "triceps_overhead"),
    ("TRICEPS", "triceps_ext"),
    ("PRESSDOWN", "triceps_ext"),
    ("SKULL", "triceps_ext"),
    ("KICKBACK", "triceps_ext"),
    ("CURL", "curl"),
    ("DIP", "dip"),
    ("LATERAL_RAISE", "raise"),
    ("FRONT_RAISE", "raise"),
    ("MILITARY", "press_vertical"),
    ("SHOULDER_PRESS", "press_vertical"),
    ("OVERHEAD_PRESS", "press_vertical"),
    ("ARNOLD", "press_vertical"),
    ("PEC_DECK", "fly"),
    ("FLY", "fly"),
    ("CROSSOVER", "fly"),
    ("BENCH", "press_horizontal"),
    ("CHEST_PRESS", "press_horizontal"),
    ("PUSH_UP", "press_horizontal"),
]
_SECONDARY = [("AND_PRESS", "press_vertical"), ("DUMBBELL_SPLIT", "carry"), ("DUMBBELL_REVERSE_LUNGE", "carry"),
              ("STEP_CLIMB", "carry"), ("STEP_UP", "carry"), ("DEADLIFT", "carry"), ("DUMBBELL_LUNGE", "carry")]
_BY_GROUP = {"Chest": "press_horizontal", "Back": "pull_horizontal", "Shoulders": "raise", "Biceps": "curl",
             "Triceps": "triceps_ext", "Legs": "squat", "Abs": "core_flex"}


def _tokens(*names: Optional[str]) -> str:
    """'_SMITH_MACHINE_BENCH_PRESS_DUMBBELL_SIDE_LUNGE_': whole-word matching (MACHINE must not match CHIN)."""
    parts = []
    for n in names:
        if n:
            parts.append(re.sub(r"[^A-Z0-9]+", "_", n.upper()).strip("_"))
    return "_" + "_".join(parts) + "_"


def movement_patterns(exercise_key: str, muscle_group: Optional[str] = None, display_name: Optional[str] = None) -> Set[str]:
    """Main movement pattern of an exercise (+ secondary ones such as holding dumbbells)."""
    k = _tokens(exercise_key, display_name)
    out: Set[str] = set()
    for word, pattern in _KEYWORDS:
        if f"_{word}_" in k or f"_{word}S_" in k:
            out.add(pattern)
            break
    for word, pattern in _SECONDARY:
        if f"_{word}_" in k:
            out.add(pattern)
    if not (out - {"carry"}) and muscle_group in _BY_GROUP:
        out.add(_BY_GROUP[muscle_group])
    return out


# ------------------------------------------------------------------ zones
# key -> label, map region, side ("lr" = left/right, "mid" = midline), pattern impacts, running impact
ZONES: Dict[str, Dict] = {
    # ---------------- front
    "neck": {"label": "Neck", "region": "neck", "sides": "mid", "run": 0,
             "impact": {"press_vertical": 2, "raise": 1, "pull_vertical": 1, "hinge": 1, "rear_delt": 1, "core_flex": 1}},
    "ac_joint": {"label": "Top of the shoulder (AC joint)", "region": "shoulder", "sides": "lr", "run": 0,
                 "impact": {"press_vertical": 3, "press_horizontal": 3, "dip": 3, "fly": 2, "raise": 2,
                            "pull_vertical": 1, "core_static": 1}},
    "shoulder_front": {"label": "Front of the shoulder", "region": "shoulder", "sides": "lr", "run": 0,
                       "impact": {"press_vertical": 3, "press_horizontal": 2, "fly": 3, "dip": 3, "raise": 2,
                                  "pull_vertical": 1, "triceps_overhead": 1, "curl": 1, "core_static": 1}},
    "shoulder_side": {"label": "Side of the shoulder (deltoid)", "region": "shoulder", "sides": "lr", "run": 0,
                      "impact": {"raise": 3, "press_vertical": 3, "press_horizontal": 1, "fly": 1, "rear_delt": 1,
                                 "pull_vertical": 1}},
    "chest": {"label": "Chest (pec muscle)", "region": "chest", "sides": "lr", "run": 0,
              "impact": {"press_horizontal": 3, "fly": 3, "dip": 3, "press_vertical": 1, "core_static": 1}},
    "pec_tendon": {"label": "Chest near the armpit (pec tendon)", "region": "chest", "sides": "lr", "run": 0,
                   "impact": {"press_horizontal": 3, "fly": 3, "dip": 3, "press_vertical": 1, "pull_vertical": 1}},
    "biceps_proximal": {"label": "Upper biceps (near the shoulder)", "region": "biceps", "sides": "lr", "run": 0,
                        "impact": {"curl": 3, "press_horizontal": 2, "fly": 2, "dip": 2, "press_vertical": 2,
                                   "pull_vertical": 2, "pull_horizontal": 1, "raise": 1}},
    "biceps_belly": {"label": "Middle of the biceps", "region": "biceps", "sides": "lr", "run": 0,
                     "impact": {"curl": 3, "pull_vertical": 2, "pull_horizontal": 2, "rear_delt": 1, "hinge": 1, "carry": 1}},
    "biceps_distal": {"label": "Lower biceps (just above the elbow)", "region": "biceps", "sides": "lr", "run": 0,
                      "impact": {"curl": 3, "pull_vertical": 3, "pull_horizontal": 2, "hinge": 2, "carry": 2, "fly": 2,
                                 "dip": 2, "press_horizontal": 1, "rear_delt": 1}},
    # the crease itself: distal biceps tendon insertion, brachialis, front of the elbow joint
    "elbow_crease": {"label": "Elbow crease (front of the elbow)", "region": "biceps", "sides": "lr", "run": 0,
                     "impact": {"curl": 3, "pull_vertical": 3, "pull_horizontal": 3, "hinge": 2, "carry": 2, "fly": 2,
                                "dip": 2, "press_horizontal": 2, "press_vertical": 1, "rear_delt": 2, "triceps_ext": 1,
                                "core_static": 1}},
    "forearm_front": {"label": "Inner forearm", "region": "forearm", "sides": "lr", "run": 0,
                      "impact": {"curl": 2, "pull_vertical": 2, "pull_horizontal": 2, "hinge": 2, "carry": 2,
                                 "press_horizontal": 1}},
    "wrist": {"label": "Wrist", "region": "forearm", "sides": "lr", "run": 0,
              "impact": {"press_horizontal": 2, "press_vertical": 2, "dip": 3, "curl": 2, "triceps_ext": 1, "hinge": 2,
                         "carry": 2, "pull_vertical": 1, "pull_horizontal": 1, "core_static": 2}},
    "hand": {"label": "Hand / fingers", "region": "forearm", "sides": "lr", "run": 0,
             "impact": {"curl": 2, "pull_vertical": 2, "pull_horizontal": 2, "hinge": 2, "carry": 2, "press_horizontal": 1,
                        "press_vertical": 1, "core_static": 2, "dip": 2}},
    "abs": {"label": "Abs", "region": "abs", "sides": "mid", "run": 1,
            "impact": {"core_flex": 3, "core_static": 2, "hinge": 1, "squat": 1}},
    "obliques": {"label": "Side of the waist (obliques)", "region": "obliques", "sides": "lr", "run": 1,
                 "impact": {"core_flex": 2, "core_static": 2, "hinge": 1, "pull_horizontal": 1}},
    "hip_flexor": {"label": "Hip crease / front of the hip (hip flexor)", "region": "hip_front", "sides": "lr", "run": 3,
                   "impact": {"core_flex": 3, "lunge": 3, "squat": 2, "knee_ext": 1}},
    "groin": {"label": "Groin / inner thigh (adductors)", "region": "hip_front", "sides": "lr", "run": 2,
              "impact": {"hip_add": 3, "lunge": 3, "squat": 2, "hip_abd": 1, "hinge": 1}},
    "quad_upper": {"label": "Upper quadriceps", "region": "quad", "sides": "lr", "run": 2,
                   "impact": {"squat": 3, "lunge": 3, "knee_ext": 2, "hip_thrust": 1, "core_flex": 1}},
    "quad_belly": {"label": "Middle of the quadriceps", "region": "quad", "sides": "lr", "run": 2,
                   "impact": {"squat": 3, "lunge": 3, "knee_ext": 3, "hip_thrust": 1}},
    "quad_lower": {"label": "Lower quadriceps (just above the knee)", "region": "quad", "sides": "lr", "run": 2,
                   "impact": {"knee_ext": 3, "squat": 3, "lunge": 3}},
    "knee_front": {"label": "Kneecap / front of the knee", "region": "knee", "sides": "lr", "run": 3,
                   "impact": {"knee_ext": 3, "squat": 3, "lunge": 3, "tibialis": 1, "hip_thrust": 1}},
    "patellar_tendon": {"label": "Just below the kneecap (patellar tendon)", "region": "knee", "sides": "lr", "run": 3,
                        "impact": {"knee_ext": 3, "squat": 3, "lunge": 3, "tibialis": 1, "hip_thrust": 1}},
    "knee_inner": {"label": "Inner side of the knee", "region": "knee", "sides": "lr", "run": 3,
                   "impact": {"lunge": 3, "squat": 2, "hip_add": 2, "knee_ext": 2, "knee_flex": 1}},
    "knee_outer": {"label": "Outer side of the knee (IT band)", "region": "knee", "sides": "lr", "run": 3,
                   "impact": {"lunge": 3, "squat": 2, "hip_abd": 2, "knee_ext": 2}},
    "shin": {"label": "Front of the shin", "region": "shin", "sides": "lr", "run": 3,
             "impact": {"tibialis": 3, "calf": 1, "lunge": 1}},
    "shin_inner": {"label": "Inner edge of the shin (shin splints)", "region": "shin", "sides": "lr", "run": 3,
                   "impact": {"tibialis": 2, "calf": 2, "lunge": 1}},
    "ankle": {"label": "Front of the ankle (ankle crease)", "region": "ankle_foot", "sides": "lr", "run": 3,
              "impact": {"calf": 3, "lunge": 3, "squat": 2, "tibialis": 2, "hinge": 1}},
    "ankle_outer": {"label": "Outer ankle (usual sprain spot)", "region": "ankle_foot", "sides": "lr", "run": 3,
                    "impact": {"calf": 3, "lunge": 3, "squat": 2, "tibialis": 2, "hip_abd": 1}},
    "ankle_inner": {"label": "Inner ankle", "region": "ankle_foot", "sides": "lr", "run": 3,
                    "impact": {"calf": 3, "lunge": 3, "squat": 2, "tibialis": 2}},
    "foot": {"label": "Top of the foot", "region": "ankle_foot", "sides": "lr", "run": 3,
             "impact": {"calf": 2, "lunge": 2, "squat": 1}},
    # ---------------- back
    "neck_back": {"label": "Back of the neck", "region": "neck_back", "sides": "mid", "run": 0,
                  "impact": {"press_vertical": 2, "raise": 2, "hinge": 2, "pull_vertical": 2, "rear_delt": 2,
                             "pull_horizontal": 1, "core_flex": 2, "carry": 1, "squat": 1}},
    "traps": {"label": "Upper back / traps", "region": "traps", "sides": "lr", "run": 0,
              "impact": {"press_vertical": 2, "raise": 2, "hinge": 2, "rear_delt": 2, "pull_horizontal": 2,
                         "pull_vertical": 1, "carry": 1}},
    "shoulder_back": {"label": "Back of the shoulder / rotator cuff", "region": "shoulder_back", "sides": "lr", "run": 0,
                      "impact": {"rear_delt": 3, "press_vertical": 3, "raise": 2, "press_horizontal": 2, "fly": 2,
                                 "pull_vertical": 2, "pull_horizontal": 2, "dip": 2}},
    "upper_back": {"label": "Between the shoulder blades", "region": "upper_back", "sides": "mid", "run": 0,
                   "impact": {"pull_horizontal": 3, "rear_delt": 3, "pull_vertical": 2, "hinge": 2}},
    "lats": {"label": "Lats (side of the back)", "region": "lats", "sides": "lr", "run": 0,
             "impact": {"pull_vertical": 3, "pull_horizontal": 3, "rear_delt": 1, "triceps_overhead": 1, "core_flex": 1}},
    "lower_back": {"label": "Lower back", "region": "lower_back", "sides": "mid", "run": 2,
                   "impact": {"hinge": 3, "squat": 3, "hip_thrust": 2, "lunge": 2, "pull_horizontal": 2,
                              "press_vertical": 2, "core_flex": 1, "curl": 1, "carry": 1}},
    "triceps_belly": {"label": "Triceps", "region": "triceps", "sides": "lr", "run": 0,
                      "impact": {"triceps_ext": 3, "triceps_overhead": 3, "dip": 3, "press_horizontal": 2,
                                 "press_vertical": 2}},
    "elbow_back": {"label": "Back of the elbow (triceps tendon)", "region": "triceps", "sides": "lr", "run": 0,
                   "impact": {"triceps_ext": 3, "triceps_overhead": 3, "dip": 3, "press_horizontal": 2,
                              "press_vertical": 2, "core_static": 1}},
    "forearm_back": {"label": "Outer forearm", "region": "forearm_back", "sides": "lr", "run": 0,
                     "impact": {"curl": 2, "pull_vertical": 2, "pull_horizontal": 2, "hinge": 2, "carry": 2, "raise": 1}},
    "elbow_outer": {"label": "Outer elbow (tennis elbow)", "region": "forearm_back", "sides": "lr", "run": 0,
                    "impact": {"pull_horizontal": 2, "pull_vertical": 2, "curl": 2, "rear_delt": 2, "hinge": 2,
                               "carry": 2, "triceps_ext": 1, "raise": 1}},
    "elbow_inner": {"label": "Inner elbow (golfer's elbow)", "region": "forearm_back", "sides": "lr", "run": 0,
                    "impact": {"curl": 3, "pull_vertical": 2, "pull_horizontal": 2, "hinge": 2, "carry": 2,
                               "press_horizontal": 1}},
    "si_joint": {"label": "Top of the buttock, next to the spine (SI joint)", "region": "glutes", "sides": "lr", "run": 2,
                 "impact": {"hinge": 3, "lunge": 3, "squat": 2, "hip_thrust": 2, "hip_abd": 1, "core_flex": 1}},
    "piriformis": {"label": "Deep in the buttock (piriformis / sciatic)", "region": "glutes", "sides": "lr", "run": 2,
                   "impact": {"hip_abd": 2, "hip_thrust": 2, "hinge": 2, "lunge": 2, "squat": 2, "hip_ext": 2, "hip_add": 1}},
    "glute": {"label": "Glutes", "region": "glutes", "sides": "lr", "run": 2,
              "impact": {"hip_thrust": 3, "hip_ext": 3, "hinge": 3, "lunge": 3, "squat": 2, "hip_abd": 2}},
    "glute_med": {"label": "Side of the hip (glute medius)", "region": "glutes", "sides": "lr", "run": 3,
                  "impact": {"hip_abd": 3, "lunge": 3, "squat": 2, "hip_thrust": 1, "hip_ext": 1}},
    "hamstring_upper": {"label": "Upper hamstring / sit bone (under the glute)", "region": "hamstring", "sides": "lr", "run": 3,
                        "impact": {"hinge": 3, "knee_flex": 3, "hip_thrust": 2, "lunge": 2, "squat": 1, "hip_ext": 2}},
    "hamstring_belly": {"label": "Middle of the hamstring", "region": "hamstring", "sides": "lr", "run": 3,
                        "impact": {"knee_flex": 3, "hinge": 3, "lunge": 2, "hip_thrust": 1, "hip_ext": 1}},
    "hamstring_lower": {"label": "Lower hamstring (near the knee)", "region": "hamstring", "sides": "lr", "run": 2,
                        "impact": {"knee_flex": 3, "hinge": 2, "lunge": 1}},
    "knee_back": {"label": "Back of the knee (knee crease)", "region": "knee_back", "sides": "lr", "run": 2,
                  "impact": {"knee_flex": 3, "squat": 2, "lunge": 2, "calf": 1, "hinge": 1}},
    "calf": {"label": "Calf", "region": "calf", "sides": "lr", "run": 3,
             "impact": {"calf": 3, "lunge": 2, "squat": 1, "tibialis": 1}},
    "achilles": {"label": "Achilles tendon", "region": "calf", "sides": "lr", "run": 3,
                 "impact": {"calf": 3, "lunge": 2, "squat": 1}},
    "heel": {"label": "Heel", "region": "calf", "sides": "lr", "run": 3,
             "impact": {"calf": 2, "lunge": 2, "squat": 1}},
    "plantar": {"label": "Arch / sole of the foot (plantar fascia)", "region": "calf", "sides": "lr", "run": 3,
                "impact": {"calf": 2, "lunge": 2, "squat": 1}},
}

# map regions -> which side of the body they are drawn on
REGION_VIEW = {
    "neck": "front", "shoulder": "front", "chest": "front", "biceps": "front", "forearm": "front", "abs": "front",
    "obliques": "front", "hip_front": "front", "quad": "front", "knee": "front", "shin": "front", "ankle_foot": "front",
    "neck_back": "back", "traps": "back", "shoulder_back": "back", "upper_back": "back", "lats": "back", "lower_back": "back",
    "triceps": "back", "forearm_back": "back", "glutes": "back", "hamstring": "back", "knee_back": "back", "calf": "back",
}


def zone_impact(zone: str, patterns: Set[str]) -> int:
    imp = ZONES.get(zone, {}).get("impact", {})
    return max((imp.get(p, 0) for p in patterns), default=0)


def zone_label(zone: str, side: Optional[str] = None) -> str:
    z = ZONES.get(zone)
    base = z["label"] if z else zone
    if side in ("left", "right") and z and z["sides"] == "lr":
        return f"{base} ({side})"
    return base


def catalog() -> List[Dict]:
    return [
        {"key": k, "label": z["label"], "region": z["region"], "view": REGION_VIEW[z["region"]], "sides": z["sides"]}
        for k, z in ZONES.items()
    ]
