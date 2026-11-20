"""
Injury return plan
==================
The user marks where it hurts (zone + side), what kind of pain it is and how
strong. That sets a starting *phase*; every exercise is then skipped or made
lighter depending on how much it loads that zone (zones.py). After a few days
the app asks "how is it going?" and the answer moves the plan:

    better -> next phase      same -> repeat the phase      worse -> one phase back
    healed -> one easy confirmation phase, then closed

Phases (how exercises that load the zone are handled; 3/2/1 = how much they load it):

    0 Rest the area     skip 3 and 2, ~70% for 1
    1 Light             skip 3, ~60% for 2, ~80% for 1
    2 Moderate          ~60% for 3, ~75% for 2, ~90% for 1
    3 Almost normal     ~85% for 3, ~90% for 2, normal for 1

Not medical advice: red flags (tingling, strong sharp pain or swelling, getting
worse while resting, no progress for weeks) always say to see a professional.
"""

from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session, selectinload

from ..database.models import Exercise, Injury, InjuryCheckin
from ..workouts.increments import min_weight, step_drop, weight_increment
from .zones import ZONES, movement_patterns, zone_impact, zone_label

PAIN_TYPES: List[Dict[str, str]] = [
    {"key": "soreness", "label": "Muscle soreness", "emoji": "😣",
     "hint": "Achy, tender muscle, like after a hard workout. Worse when you press or stretch it."},
    {"key": "tightness", "label": "Tightness / stiffness", "emoji": "🪢",
     "hint": "Feels tight or knotted, like a cramp or a contracture. Better once you warm up."},
    {"key": "swelling", "label": "Swelling / inflammation", "emoji": "🎈",
     "hint": "The area looks puffy or bigger, feels warm or throbs."},
    {"key": "sharp", "label": "Sharp / stabbing pain", "emoji": "⚡",
     "hint": "A sudden, sharp pain with a specific movement, or you felt a pull or a 'pop'."},
    {"key": "joint", "label": "Joint pain", "emoji": "🦴",
     "hint": "Deep pain inside the joint (knee, elbow, shoulder...), when bending or putting weight on it."},
    {"key": "tingling", "label": "Tingling / numbness", "emoji": "🫨",
     "hint": "Pins and needles, burning or numb feeling, sometimes going down the arm or leg."},
    {"key": "bruise", "label": "Knock / bruise", "emoji": "🟣",
     "hint": "You hit it: it hurts to touch, maybe a bruise, but it moves normally."},
]
PAIN_BY_KEY = {p["key"]: p for p in PAIN_TYPES}

SEVERITIES: List[Dict[str, str]] = [
    {"key": "mild", "label": "Mild", "hint": "I notice it, but I can train and do my day normally."},
    {"key": "moderate", "label": "Moderate", "hint": "It bothers me in some movements or exercises."},
    {"key": "strong", "label": "Strong", "hint": "It hurts a lot, limits movements or my daily life."},
]
SEVERITY_KEYS = [s["key"] for s in SEVERITIES]

# pain type -> severity -> (starting phase, days until the first check-in)
INITIAL = {
    "soreness": {"mild": (3, 2), "moderate": (2, 3), "strong": (1, 3)},
    "tightness": {"mild": (3, 3), "moderate": (2, 3), "strong": (1, 4)},
    "bruise": {"mild": (3, 3), "moderate": (2, 4), "strong": (0, 5)},
    "joint": {"mild": (2, 5), "moderate": (1, 7), "strong": (0, 7)},
    "sharp": {"mild": (1, 5), "moderate": (0, 7), "strong": (0, 7)},
    "swelling": {"mild": (1, 4), "moderate": (0, 5), "strong": (0, 7)},
    "tingling": {"mild": (1, 4), "moderate": (0, 5), "strong": (0, 7)},
}

PHASES = {
    0: {"label": "Rest the area", "days": 5,
        "summary": "No exercises that load this area. The rest of your training goes on as normal."},
    1: {"label": "Light", "days": 4,
        "summary": "Exercises that load it directly are skipped; the rest go much lighter (~60-80%)."},
    2: {"label": "Moderate", "days": 5,
        "summary": "Everything comes back, lighter (~60-90%) with high reps and no pain above 3/10."},
    3: {"label": "Almost normal", "days": 5,
        "summary": "Close to your usual weights (~85-90%). If it stays quiet, the plan ends."},
}

# phase -> impact (3/2/1) -> share of the weight, None = skip the exercise
LOAD_FACTOR = {
    0: {3: None, 2: None, 1: 0.70},
    1: {3: None, 2: 0.60, 1: 0.80},
    2: {3: 0.60, 2: 0.75, 1: 0.90},
    3: {3: 0.85, 2: 0.90, 1: 1.00},
}

TIPS = {
    "soreness": "Usual after training: it clears in 2-4 days. Easy movement, sleep and food help more than total rest.",
    "tightness": "Warm up well and add gentle mobility. Stop if it turns into a sharp pain.",
    "swelling": "Rest the area, ice 10-15 min a few times a day and keep it raised the first days. "
                "If it is big, hot, bruised or you can't use it, see a doctor.",
    "sharp": "Don't train through sharp pain. If you felt a 'pop', see a bruise or lost strength, see a doctor.",
    "joint": "Only move in the range that doesn't hurt; avoid deep loaded bending of that joint.",
    "tingling": "Nerve-type symptoms: avoid the positions that trigger them and see a professional if they last "
                "more than a few days or you lose strength.",
    "bruise": "Usually better within days. Avoid direct pressure on it.",
}

ANSWERS = ("better", "same", "worse", "healed")
MAX_DAYS_BEFORE_PRO = 28


def _initial_flags(pain: str, severity: str) -> bool:
    return pain == "tingling" or (severity == "strong" and pain in ("sharp", "swelling", "joint")) or \
        (pain == "sharp" and severity == "moderate")


def create_injury(db: Session, zone: str, side: Optional[str], pain_type: str, severity: str,
                  today: date, note: Optional[str] = None, started_on: Optional[date] = None) -> Injury:
    """
    `started_on` can be in the past (an injury logged late): the plan starts today from what he
    tells now (pain type + how strong it is NOW), but the history knows since when it limited him.
    """
    if zone not in ZONES:
        raise ValueError(f"Unknown zone '{zone}'")
    if pain_type not in INITIAL:
        raise ValueError(f"Unknown pain type '{pain_type}'")
    if severity not in SEVERITY_KEYS:
        raise ValueError(f"Unknown severity '{severity}'")
    if ZONES[zone]["sides"] == "mid":
        side = None
    elif side not in ("left", "right"):
        raise ValueError("Pick left or right")
    start = started_on or today
    if start > today:
        raise ValueError("The start date can't be in the future")
    phase, days = INITIAL[pain_type][severity]
    # Logged late: weeks have already gone by. If it is not strong now (the answer is about TODAY),
    # those weeks count as recovery already done: one phase forward per 2 weeks, at most 2.
    # Nerve symptoms (tingling) never skip phases.
    elapsed = (today - start).days
    if severity != "strong" and pain_type != "tingling" and elapsed >= 14:
        phase = min(3, phase + min(2, elapsed // 14))
    inj = Injury(zone=zone, side=side, pain_type=pain_type, severity=severity, phase=phase, status="active",
                 started_on=start, next_checkin=today + timedelta(days=days), same_count=0,
                 see_professional=_initial_flags(pain_type, severity), note=(note or None))
    db.add(inj)
    db.flush()
    return inj


def checkin(db: Session, inj: Injury, answer: str, today: date, note: Optional[str] = None) -> Injury:
    """Moves the plan with the answer to 'how is it going?'."""
    if answer not in ANSWERS:
        raise ValueError(f"Answer must be one of {', '.join(ANSWERS)}")
    if inj.status != "active":
        raise ValueError("This injury is already closed")
    before = inj.phase
    if answer == "healed":
        if inj.phase >= 3:
            inj.status, inj.resolved_on, inj.next_checkin = "resolved", today, None
        else:
            inj.phase, inj.next_checkin = 3, today + timedelta(days=4)  # one easy week to confirm
        inj.same_count = 0
    elif answer == "better":
        if inj.phase >= 3:
            inj.next_checkin = today + timedelta(days=4)
        else:
            inj.phase += 1
            inj.next_checkin = today + timedelta(days=PHASES[inj.phase]["days"])
        inj.same_count = 0
    elif answer == "same":
        inj.same_count += 1
        inj.next_checkin = today + timedelta(days=4)
        if inj.same_count >= 2:
            inj.see_professional = True
    else:  # worse
        if inj.phase == 0:
            inj.see_professional = True
        inj.phase = max(0, inj.phase - 1)
        inj.next_checkin = today + timedelta(days=3)
        inj.same_count = 0
    if inj.status == "active" and (today - inj.started_on).days >= MAX_DAYS_BEFORE_PRO:
        inj.see_professional = True
    db.add(InjuryCheckin(injury_id=inj.id, day=today, answer=answer, phase_before=before, phase_after=inj.phase,
                         note=(note or None)))
    db.flush()
    return inj


def active_injuries(db: Session, today: Optional[date] = None) -> List[Injury]:
    q = db.query(Injury).filter(Injury.status == "active")
    if today is not None:
        q = q.filter(Injury.started_on <= today)
    return q.order_by(Injury.started_on).all()


# ------------------------------------------------------------------ effect on exercises
def exercise_effect(injuries: List[Injury], exercise_key: str, muscle_group: Optional[str],
                    display_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The most restrictive thing any active injury asks for this exercise (None = not affected)."""
    patterns = movement_patterns(exercise_key, muscle_group, display_name)
    worst: Optional[Dict[str, Any]] = None
    for inj in injuries:
        impact = zone_impact(inj.zone, patterns)
        if impact <= 0:
            continue
        factor = LOAD_FACTOR[inj.phase][impact]
        if factor is not None and factor >= 1.0:
            continue
        rank = -1.0 if factor is None else factor
        if worst is None or rank < worst["_rank"]:
            worst = {"_rank": rank, "skip": factor is None, "factor": factor, "impact": impact, "injury": inj}
    if worst:
        worst.pop("_rank")
    return worst


def adjust_for_injuries(suggestion: Dict[str, Any], effect: Optional[Dict[str, Any]], exercise_key: str) -> Dict[str, Any]:
    """Applies an injury effect to a plan suggestion (returns a new dict)."""
    if not effect:
        return suggestion
    s = dict(suggestion)
    inj: Injury = effect["injury"]
    where = zone_label(inj.zone, inj.side)
    phase = PHASES[inj.phase]["label"]
    original = {"action": s["action"], "weight": s["suggested_weight"], "reps": s["suggested_reps"]}
    reasons = list(s.get("reasons") or [])
    if effect["skip"]:
        s.update({"action": "SKIP", "headline": "Skip today", "suggested_weight": 0.0})
        reasons.insert(0, f"Injury ({where}, phase '{phase}'): this exercise loads that area. Skip it today.")
    else:
        inc = s.get("increment") or weight_increment(exercise_key)
        base = s.get("working_weight") or s["suggested_weight"]
        base = min(base, s["suggested_weight"]) if s["suggested_weight"] > 0 else base
        pct = round(effect["factor"] * 100)
        if base > 0:
            new_w = round(base - step_drop(base, 1 - effect["factor"], inc), 1)
            new_w = max(new_w, min_weight(exercise_key), 0.0)
            s.update({"action": "DELOAD", "headline": f"⬇ {new_w:g} lb (injury)", "suggested_weight": new_w})
            reasons.insert(0, f"Injury ({where}, phase '{phase}'): ~{pct}% of your {base:g} lb. "
                              "Slow and controlled; stop the set if the pain goes above 3/10.")
        else:
            reasons.insert(0, f"Injury ({where}, phase '{phase}'): fewer reps and stop if the pain goes above 3/10.")
    s["reasons"] = reasons
    s["injury_adjustment"] = {
        "injury_id": inj.id, "zone": inj.zone, "label": where, "phase": inj.phase, "phase_label": phase,
        "skip": effect["skip"], "factor": effect["factor"], "original": original,
    }
    return s


def running_advice(inj: Injury) -> Optional[str]:
    run = ZONES.get(inj.zone, {}).get("run", 0)
    if run <= 0:
        return None
    if inj.phase <= 1 and run >= 2:
        return "Pause running until the next check-in."
    if inj.phase <= 1:
        return "Only short easy runs, and stop if it hurts."
    if inj.phase == 2:
        return "Easy runs only (no intervals or long runs); stop if it hurts." if run >= 2 else "Running is fine if it doesn't hurt."
    return "Normal running if it stays pain-free."


# ------------------------------------------------------------------ API payloads
def injury_dict(inj: Injury, today: date, exercises: Optional[List[Exercise]] = None) -> Dict[str, Any]:
    phase = PHASES[inj.phase]
    pain = PAIN_BY_KEY.get(inj.pain_type, {"label": inj.pain_type})
    due = inj.status == "active" and inj.next_checkin is not None and inj.next_checkin <= today
    out: Dict[str, Any] = {
        "id": inj.id,
        "zone": inj.zone,
        "side": inj.side,
        "label": zone_label(inj.zone, inj.side),
        "zone_label": ZONES.get(inj.zone, {}).get("label", inj.zone),
        "region": ZONES.get(inj.zone, {}).get("region"),
        "pain_type": inj.pain_type,
        "pain_label": pain["label"],
        "severity": inj.severity,
        "status": inj.status,
        "phase": inj.phase,
        "phase_label": phase["label"],
        "phase_summary": phase["summary"],
        "started_on": inj.started_on.isoformat(),
        "days_since_start": (today - inj.started_on).days,
        "next_checkin": inj.next_checkin.isoformat() if inj.next_checkin else None,
        "checkin_due": due,
        "see_professional": inj.see_professional,
        "tip": TIPS.get(inj.pain_type),
        "running": running_advice(inj) if inj.status == "active" else None,
        "note": inj.note,
        "resolved_on": inj.resolved_on.isoformat() if inj.resolved_on else None,
        "checkins": [
            {"day": c.day.isoformat(), "answer": c.answer, "phase_before": c.phase_before, "phase_after": c.phase_after}
            for c in (inj.checkins or [])
        ],
    }
    if exercises is not None and inj.status == "active":
        affected = []
        for ex in exercises:
            group = ex.metadata_info.muscle_group if ex.metadata_info else None
            eff = exercise_effect([inj], ex.name, group, ex.display_name)
            if not eff:
                continue
            affected.append({
                "exercise_id": ex.id, "name": ex.display_name, "muscle_group": group,
                "skip": eff["skip"], "percent": None if eff["skip"] else round(eff["factor"] * 100),
            })
        affected.sort(key=lambda a: (not a["skip"], a["percent"] or 0, a["name"]))
        out["affected_exercises"] = affected
    return out


def injuries_payload(db: Session, today: date) -> Dict[str, Any]:
    exercises = db.query(Exercise).options(selectinload(Exercise.metadata_info)).all()
    rows = (
        db.query(Injury).options(selectinload(Injury.checkins))
        .order_by(Injury.status.asc(), Injury.started_on.desc()).all()
    )
    active = [injury_dict(i, today, exercises) for i in rows if i.status == "active"]
    resolved = [injury_dict(i, today) for i in rows if i.status != "active"][:15]
    return {
        "today": today.isoformat(),
        "active": active,
        "resolved": resolved,
        "due": [i["id"] for i in active if i["checkin_due"]],
    }


def catalog_payload() -> Dict[str, Any]:
    from .zones import catalog
    return {
        "zones": catalog(),
        "pain_types": PAIN_TYPES,
        "severities": SEVERITIES,
        "phases": [{"phase": k, "label": v["label"], "summary": v["summary"]} for k, v in PHASES.items()],
        "answers": [
            {"key": "better", "label": "Better", "emoji": "🙂"},
            {"key": "same", "label": "The same", "emoji": "😐"},
            {"key": "worse", "label": "Worse", "emoji": "😟"},
            {"key": "healed", "label": "It doesn't hurt anymore", "emoji": "💪"},
        ],
    }
