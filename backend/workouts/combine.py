"""
A combined day is one session, not two
======================================
Chest + back is not both routines in a row (15 exercises): each muscle keeps its main
movements, one per movement pattern, with at most 3 working sets. 6 exercises and about
18 sets: he does at most 6 (7 on some upper days). What is left out stays in the single-muscle routines.
"""

from typing import Any, Dict, List

EXERCISES_PER_PART = 3
MAX_SETS = 3

# Movement patterns per split, most important first. Each slot takes the first exercise of the
# routine (the user's main lifts come first) matching its words; words are tried in order.
SLOTS = {
    "chest": (("BENCH_PRESS", "CHEST_PRESS"), ("INCLINE",), ("PRESSDOWN", "TRICEPS", "DIP"), ("PEC_DECK", "FLY", "FLYE", "CROSSOVER")),
    "back": (("PULLDOWN", "PULL_UP", "CHIN_UP"), ("ROW",), ("CURL",), ("REVERSE_PEC", "REVERSE_FLY", "FACE_PULL")),
    "shoulders": (("SHOULDER_PRESS", "OVERHEAD"), ("LATERAL_RAISE",), ("REVERSE", "FACE_PULL"), ("CURL", "TRICEPS", "PRESSDOWN")),
}
EXTRAS = ("KNEE_TO_CHEST", "CRUNCH", "PLANK", "SIT_UP", "LEG_RAISE")  # abs: not the point of a combined day


def _matches(key: str, slot: int, split: str) -> bool:
    if split == "chest" and slot == 0 and "INCLINE" in key:
        return False  # the incline press has its own slot
    if split == "chest" and slot == 3 and "REVERSE" in key:
        return False
    if split == "back" and slot == 1 and "UPRIGHT" in key:
        return False
    return True


def pick_main(exercises: List[Dict[str, Any]], split: str, limit: int = EXERCISES_PER_PART) -> List[Dict[str, Any]]:
    """The exercises of one split that go into a combined day, in the routine's order."""
    usable = [e for e in exercises
              if e["suggestion"].get("action") != "SKIP"
              and not any(w in e["exercise_key"].upper() for w in EXTRAS)]
    chosen: List[int] = []
    for slot, words in enumerate(SLOTS.get(split, ())):
        # a main movement left out last time (the curl) still counts; one done last time comes first
        found = next((i for w in words for skipped in (False, True) for i, e in enumerate(usable)
                      if bool(e.get("skipped_last_time")) == skipped and i not in chosen and w in e["exercise_key"].upper() and _matches(e["exercise_key"].upper(), slot, split)), None)
        if found is not None:
            chosen.append(found)
    for i in range(len(usable)):  # not enough patterns recognised: fill with the next ones of the routine
        if len(chosen) >= limit:
            break
        if i not in chosen and not usable[i].get("skipped_last_time"):
            chosen.append(i)
    return [usable[i] for i in sorted(chosen[:limit])]
