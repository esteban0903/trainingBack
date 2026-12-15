"""
Order of a gym session, and what can go as a superset
=====================================================
His rule: biceps and triceps always go at the end. One of each is done as a superset when the
two don't need two fixed stations (cable triceps + barbell curl: yes; two machines: no).
"""

from typing import Any, Dict, List

ARMS = ("Triceps", "Biceps")
STATION_WORDS = ("CABLE", "PRESSDOWN", "PUSHDOWN", "PULLDOWN", "MACHINE", "PEC_DECK", "SMITH", "PREACHER")


def is_station(exercise_key: str) -> bool:
    """A fixed machine or pulley: you stay there. Dumbbells and bars can be taken along."""
    return any(w in (exercise_key or "").upper() for w in STATION_WORDS)


def order_session(exercises: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Same exercises, arms last; a compatible triceps + biceps pair is marked as a superset."""
    main = [e for e in exercises if e.get("muscle_group") not in ARMS]
    arms = [e for e in exercises if e.get("muscle_group") in ARMS]
    for e in exercises:
        e["superset"] = None
    doable = [e for e in arms if (e.get("suggestion") or {}).get("action") != "SKIP"]
    pair = next(([t, b] for t in doable if t["muscle_group"] == "Triceps" for b in doable
                 if b["muscle_group"] == "Biceps" and not (is_station(t["exercise_key"]) and is_station(b["exercise_key"]))), [])
    for e in pair:
        e["superset"] = "arms"
        if e.get("name"):
            e["name"] = f"{e['name']} (superset)"
    return main + [e for e in arms if e not in pair] + pair
