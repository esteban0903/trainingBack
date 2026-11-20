"""
Running sessions from text -> Garmin workouts
=============================================
The user pastes the week's runs in a simple format and the app builds Garmin
running workouts (steps, repeats, targets) and schedules them on the watch.

    Martes 28/10 · Series
    - Calentamiento 10 min @Z2
    - Descanso libre
    - 3x
      - Correr 100 m @3:40
      - Recuperar 1000 m
    - 2x
      - Correr 200 m @3:50-4:00 @150-165ppm
      - Descanso 90 s
    - Enfriamiento 10 min

    Domingo 2/11 · Largo
    - Correr 14 km

* Session line: a date (28/10, 28/10/2026, 2026-10-28) and/or a weekday, then a title.
* Step lines start with "-" (or "*", "•"). Type: calentamiento, correr, recuperar,
  descanso, enfriamiento (English words work too).
* How a step ends: "10 min", "90 s", "1:30" (time), "400 m", "1.5 km" (distance),
  or "libre" / nothing = when you press the lap button.
* "3x" (or "3 veces") repeats the indented steps below it; repeats can be nested.
* Targets (optional, up to 2 per step): pace "@4:30" (±5 s) or "@4:20-4:40" (min/km),
  heart-rate zone "@Z2", heart rate "@150-160ppm".
"""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple, Union

# ------------------------------------------------------------------ vocabulary
STEP_TYPES: Dict[str, Tuple[int, str, str]] = {
    # key: (Garmin stepTypeId, stepTypeKey, label)
    "warmup": (1, "warmup", "Warm-up"),
    "cooldown": (2, "cooldown", "Cool-down"),
    "interval": (3, "interval", "Run"),
    "recovery": (4, "recovery", "Recovery"),
    "rest": (5, "rest", "Rest"),
}

TYPE_WORDS: List[Tuple[str, str]] = [
    # (normalized word prefix, step type) - first match wins, longer phrases first
    ("vuelta a la calma", "cooldown"),
    ("calentamiento", "warmup"), ("calentar", "warmup"), ("calienta", "warmup"), ("warmup", "warmup"),
    ("warm up", "warmup"), ("warm-up", "warmup"),
    ("enfriamiento", "cooldown"), ("enfriar", "cooldown"), ("cooldown", "cooldown"), ("cool down", "cooldown"),
    ("cool-down", "cooldown"),
    ("recuperacion", "recovery"), ("recuperar", "recovery"), ("recupera", "recovery"), ("trote suave", "recovery"),
    ("trotar", "recovery"), ("trote", "recovery"), ("recovery", "recovery"), ("jog", "recovery"),
    ("descanso", "rest"), ("descansar", "rest"), ("descansa", "rest"), ("pausa", "rest"), ("rest", "rest"),
    ("caminar", "rest"), ("caminata", "rest"), ("walk", "rest"),
    ("correr", "interval"), ("corre", "interval"), ("carrera", "interval"), ("serie", "interval"),
    ("series", "interval"), ("intervalo", "interval"), ("rapido", "interval"), ("run", "interval"),
    ("interval", "interval"), ("sprint", "interval"), ("rodaje", "interval"), ("rodar", "interval"),
]

WEEKDAYS = {
    "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3, "viernes": 4, "sabado": 5, "domingo": 6,
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
    "lun": 0, "mar": 1, "mie": 2, "jue": 3, "vie": 4, "sab": 5, "dom": 6,
}

LAP_WORDS = ("libre", "sin tiempo", "sin definir", "sin limite", "lap", "hasta lap", "boton lap", "open")
BULLETS = ("-", "*", "•", "–", "—")
PACE_TOLERANCE_S = 5


def _norm(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in t if not unicodedata.combining(c)).lower().strip()


# ------------------------------------------------------------------ model
@dataclass
class Target:
    kind: str                       # pace | hr_zone | hr
    low: Optional[float] = None     # pace: seconds/km (fast end) | hr: bpm
    high: Optional[float] = None    # pace: seconds/km (slow end) | hr: bpm
    zone: Optional[int] = None

    def label(self) -> str:
        if self.kind == "hr_zone":
            return f"HR zone {self.zone}"
        if self.kind == "hr":
            return f"{int(self.low)}-{int(self.high)} bpm"
        return f"{_fmt_pace(self.low)}-{_fmt_pace(self.high)}/km"


@dataclass
class Step:
    type: str                         # warmup | interval | recovery | rest | cooldown
    end: str                          # time | distance | lap
    value: Optional[float] = None     # seconds or meters
    targets: List[Target] = field(default_factory=list)
    note: Optional[str] = None
    line: int = 0


@dataclass
class Repeat:
    times: int
    steps: List[Union["Step", "Repeat"]] = field(default_factory=list)
    line: int = 0


Node = Union[Step, Repeat]


@dataclass
class Session:
    date: Optional[date]
    title: str
    steps: List[Node] = field(default_factory=list)
    line: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)


# ------------------------------------------------------------------ helpers
def _fmt_pace(sec_per_km: Optional[float]) -> str:
    if sec_per_km is None:
        return "?"
    s = int(round(sec_per_km))
    return f"{s // 60}:{s % 60:02d}"


def _fmt_seconds(s: float) -> str:
    s = int(round(s))
    if s % 60 == 0 and s >= 60:
        return f"{s // 60} min"
    if s > 60:
        return f"{s // 60}:{s % 60:02d} min"
    return f"{s} s"


def _fmt_distance(m: float) -> str:
    return f"{m / 1000:g} km" if m >= 1000 and m % 100 == 0 else f"{int(m)} m"


def _num(text: str) -> float:
    return float(text.replace(",", "."))


def _parse_date_header(text: str, today: date) -> Tuple[Optional[date], str]:
    """Returns (date or None, title)."""
    t = text.strip()
    found: Optional[date] = None
    weekday: Optional[int] = None

    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        found = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        t = (t[:m.start()] + " " + t[m.end():]).strip()
    else:
        m = re.search(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b", t)
        if m:
            d, mo = int(m.group(1)), int(m.group(2))
            y = int(m.group(3)) if m.group(3) else None
            if y is not None and y < 100:
                y += 2000
            if y is None:
                y = today.year
                # dates more than a month in the past are next year's
                if date(y, mo, d) < today - timedelta(days=31):
                    y += 1
            found = date(y, mo, d)
            t = (t[:m.start()] + " " + t[m.end():]).strip()

    words = re.split(r"[\s,·:|]+", t, maxsplit=1)
    if words and _norm(words[0]).rstrip(".") in WEEKDAYS:
        weekday = WEEKDAYS[_norm(words[0]).rstrip(".")]
        t = words[1] if len(words) > 1 else ""

    if found is None and weekday is not None:
        found = today + timedelta(days=(weekday - today.weekday()) % 7)

    title = re.sub(r"^[\s·\-–—:|,]+", "", t).strip() or "Run"
    return found, title[:60]


AMOUNT_PATTERNS = [
    (re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:h|hr|hrs|hora|horas)\b"), "time", 3600.0),
    (re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:min|mins|minuto|minutos|')(?![a-z])"), "time", 60.0),
    (re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:s|seg|segs|segundo|segundos|sec|secs|\")(?![a-z])"), "time", 1.0),
    (re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:km|k|kms|kilometros?)(?![a-z])"), "distance", 1000.0),
    (re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:m|mts|mt|metros?)(?![a-z])"), "distance", 1.0),
]


def _parse_target(tok: str) -> Optional[Target]:
    t = _norm(tok).lstrip("@").strip()
    t = re.sub(r"^(ritmo|pace|a)\s+", "", t)
    m = re.fullmatch(r"(?:z|zona|zone)\s*([1-5])", t)
    if m:
        return Target("hr_zone", zone=int(m.group(1)))
    m = re.fullmatch(r"(\d{2,3})\s*-\s*(\d{2,3})\s*(?:ppm|bpm|lpm|pulsaciones)", t)
    if m:
        lo, hi = sorted((int(m.group(1)), int(m.group(2))))
        return Target("hr", low=lo, high=hi)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?:\s*-\s*(\d{1,2}):(\d{2}))?\s*(?:/\s*km|min/km|min)?", t)
    if m:
        a = int(m.group(1)) * 60 + int(m.group(2))
        if m.group(3):
            b = int(m.group(3)) * 60 + int(m.group(4))
            lo, hi = sorted((a, b))
        else:
            lo, hi = a - PACE_TOLERANCE_S, a + PACE_TOLERANCE_S
        return Target("pace", low=lo, high=hi)
    return None


def _parse_step(text: str, line_no: int) -> Tuple[Optional[Step], Optional[str]]:
    raw = text.strip()
    # targets: "@..." up to the next "@"
    parts = raw.split("@")
    body, target_toks = parts[0], [p.strip() for p in parts[1:] if p.strip()]
    targets: List[Target] = []
    for tok in target_toks:
        tgt = _parse_target(tok)
        if tgt is None:
            return None, f"I don't understand the target '@{tok}' (use @4:30, @4:20-4:40, @Z2 or @150-160ppm)"
        targets.append(tgt)
    if len(targets) > 2:
        return None, "A step can have at most 2 targets"

    n = _norm(body)
    step_type = None
    for word, kind in TYPE_WORDS:
        if re.search(rf"(?<![a-z]){re.escape(word)}", n):
            step_type = kind
            n = re.sub(rf"(?<![a-z]){re.escape(word)}[a-z]*", " ", n, count=1)
            break

    end, value = "lap", None
    if any(w in n for w in LAP_WORDS):
        for w in LAP_WORDS:
            n = n.replace(w, " ")
    else:
        m = re.search(r"\b(\d{1,2}):(\d{2})\b", n)  # 1:30 = time
        if m:
            end, value = "time", int(m.group(1)) * 60 + int(m.group(2))
            n = n[:m.start()] + " " + n[m.end():]
        else:
            for pat, kind, factor in AMOUNT_PATTERNS:
                m = pat.search(n)
                if m:
                    end, value = kind, _num(m.group(1)) * factor
                    n = n[:m.start()] + " " + n[m.end():]
                    break

    if step_type is None:
        if end == "lap" and not targets:
            return None, f"I don't know what kind of step '{raw}' is (start with Calentamiento, Correr, Recuperar, Descanso or Enfriamiento)"
        step_type = "interval"
    if value is not None and value <= 0:
        return None, "Duration/distance must be greater than 0"

    note = re.sub(r"\s+", " ", n).strip(" ,.;:-") or None
    return Step(step_type, end, value, targets, note=note[:60] if note else None, line=line_no), None


# ------------------------------------------------------------------ parser
def parse_week(text: str, today: Optional[date] = None) -> List[Session]:
    today = today or date.today()
    sessions: List[Session] = []
    current: Optional[Session] = None
    # stack of (indent, list to append to)
    stack: List[Tuple[int, List[Node]]] = []

    for line_no, raw_line in enumerate((text or "").splitlines(), start=1):
        if not raw_line.strip() or raw_line.strip().startswith("#"):
            continue
        expanded = raw_line.replace("\t", "    ")
        indent = len(expanded) - len(expanded.lstrip(" "))
        content = expanded.strip()
        is_bullet = content.startswith(BULLETS)
        if is_bullet:
            content = content.lstrip("".join(BULLETS)).strip()

        if not is_bullet and indent == 0:
            when, title = _parse_date_header(content, today)
            current = Session(when, title, line=line_no)
            if when is None:
                current.errors.append({"line": line_no, "message": f"'{content}' needs a date (28/10) or a weekday (Martes)"})
            sessions.append(current)
            stack = [(-1, current.steps)]
            continue

        if current is None:
            sessions.append(Session(None, "?", line=line_no, errors=[{"line": line_no, "message": "Start with a session line like 'Martes 28/10 · Series' before the steps"}]))
            current = sessions[-1]
            stack = [(-1, current.steps)]

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        target_list = stack[-1][1]

        m = re.fullmatch(r"(\d{1,2})\s*(?:x|veces|times|series de|rondas?|vueltas?)\b[\s:]*(.*)", _norm(content))
        if m:
            times = int(m.group(1))
            if not 1 <= times <= 50:
                current.errors.append({"line": line_no, "message": "Repeats must be between 1 and 50"})
                continue
            rep = Repeat(times, line=line_no)
            rest = content[re.search(r"(?i)(x|veces|times|series de|rondas?|vueltas?)", content).end():].strip(" :")
            if re.search(r"\d|@|libre", _norm(rest)):
                # one-liner: "3x 400 m @4:00" repeats that single step
                step, err = _parse_step(rest, line_no)
                if err:
                    current.errors.append({"line": line_no, "message": err})
                    continue
                rep.steps.append(step)
                target_list.append(rep)
                continue
            target_list.append(rep)
            stack.append((indent, rep.steps))
            continue

        step, err = _parse_step(content, line_no)
        if err:
            current.errors.append({"line": line_no, "message": err})
            continue
        target_list.append(step)

    for s in sessions:
        if not s.steps and not s.errors:
            s.errors.append({"line": s.line, "message": "This session has no steps"})
        for r in _iter_repeats(s.steps):
            if not r.steps:
                s.errors.append({"line": r.line, "message": f"'{r.times}x' needs indented steps below it"})
    return sessions


def _iter_repeats(nodes: List[Node]):
    for n in nodes:
        if isinstance(n, Repeat):
            yield n
            yield from _iter_repeats(n.steps)


def _flat(nodes: List[Node], times: int = 1):
    for n in nodes:
        if isinstance(n, Repeat):
            yield from _flat(n.steps, times * n.times)
        else:
            yield n, times


# ------------------------------------------------------------------ summaries
def infer_kind(session: Session) -> str:
    """easy | intervals | tempo | long | race, for the gym load planner."""
    t = _norm(session.title)
    # "Carrera" is Spanish for "run" ("Carrera Corta", "Carrera Larga"): it never means a race on its
    # own. Only explicit race words count ("media" alone matched "intermedia", so it needs "maraton").
    if RACE_WORDS.search(t):
        return "race"
    if "tempo" in t or "umbral" in t:
        return "tempo"
    dist = total_distance_m(session)
    # a "Carrera Larga" of 3-4 km is long only for the week, not a long run that tires the legs for days
    if any(w in t for w in ("largo", "larga", "long", "fondo")) and (dist == 0 or dist >= 10000):
        return "long"
    if dist >= 14000:
        return "long"
    if any(isinstance(n, Repeat) for n in session.steps) or any(w in t for w in ("serie", "interval", "fartlek", "cambios")):
        return "intervals"
    return "easy"


RACE_WORDS = re.compile(r"\b(race|competencia|competicion|maraton|half marathon|marathon)\b")


def kind_from_saved(title: Optional[str], workout: Dict[str, Any]) -> str:
    """infer_kind for a session already stored as JSON (session_dict output): used to fix old rows."""
    t = _norm(title or workout.get("title") or "")
    if RACE_WORDS.search(t):
        return "race"
    if "tempo" in t or "umbral" in t:
        return "tempo"
    dist = float(workout.get("distance_km") or 0) * 1000
    if any(w in t for w in ("largo", "larga", "long", "fondo")) and (dist == 0 or dist >= 10000):
        return "long"
    if dist >= 14000:
        return "long"
    has_repeat = any("repeat" in n for n in workout.get("steps") or [] if isinstance(n, dict))
    if has_repeat or any(w in t for w in ("serie", "interval", "fartlek", "cambios")):
        return "intervals"
    return "easy"


def total_distance_m(session: Session) -> float:
    return sum(s.value * k for s, k in _flat(session.steps) if s.end == "distance")


def estimated_seconds(session: Session, assumed_pace_s_per_km: float = 360.0) -> int:
    total = 0.0
    for s, k in _flat(session.steps):
        if s.end == "time":
            total += s.value * k
        elif s.end == "distance":
            pace = next((t for t in s.targets if t.kind == "pace"), None)
            p = (pace.low + pace.high) / 2 if pace else assumed_pace_s_per_km
            total += s.value / 1000.0 * p * k
    return int(total)


def step_label(s: Step) -> str:
    what = STEP_TYPES[s.type][2]
    how = _fmt_seconds(s.value) if s.end == "time" else _fmt_distance(s.value) if s.end == "distance" else "until lap"
    out = f"{what} {how}"
    if s.targets:
        out += " @ " + " + ".join(t.label() for t in s.targets)
    if s.note:
        out += f" ({s.note})"
    return out


def session_to_dict(s: Session) -> Dict[str, Any]:
    def nodes(ns: List[Node]):
        out = []
        for n in ns:
            if isinstance(n, Repeat):
                out.append({"repeat": n.times, "steps": nodes(n.steps)})
            else:
                out.append({
                    "type": n.type, "end": n.end, "value": n.value, "note": n.note, "label": step_label(n),
                    "targets": [t.__dict__ for t in n.targets],
                })
        return out

    return {
        "date": s.date.isoformat() if s.date else None,
        "title": s.title,
        "kind": infer_kind(s),
        "steps": nodes(s.steps),
        "distance_km": round(total_distance_m(s) / 1000.0, 2),
        "estimated_minutes": round(estimated_seconds(s) / 60),
        "errors": s.errors,
        "ok": not s.errors and s.date is not None,
    }


def session_from_dict(d: Dict[str, Any]) -> Session:
    def nodes(items):
        out: List[Node] = []
        for it in items:
            if "repeat" in it:
                out.append(Repeat(int(it["repeat"]), nodes(it["steps"])))
            else:
                out.append(Step(it["type"], it["end"], it.get("value"),
                                [Target(**t) for t in it.get("targets", [])], note=it.get("note")))
        return out

    return Session(date.fromisoformat(d["date"]) if d.get("date") else None, d.get("title") or "Run", nodes(d.get("steps") or []))


# ------------------------------------------------------------------ Garmin JSON
RUNNING = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
END_CONDITIONS = {
    "lap": {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1, "displayable": True},
    "time": {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True},
    "distance": {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True},
    "iterations": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False},
}
NO_TARGET = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}


def _target_fields(t: Target, prefix: str, order: int) -> Dict[str, Any]:
    key = (lambda k: prefix + k[0].upper() + k[1:]) if prefix else (lambda k: k)
    if t.kind == "hr_zone":
        tt = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": order}
        return {key("targetType"): tt, key("zoneNumber"): t.zone, key("targetValueOne"): None, key("targetValueTwo"): None}
    if t.kind == "hr":
        tt = {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": order}
        return {key("targetType"): tt, key("targetValueOne"): float(t.low), key("targetValueTwo"): float(t.high), key("zoneNumber"): None}
    # pace: Garmin wants m/s, the slower pace (smaller speed) is value one
    tt = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone", "displayOrder": order}
    slow_mps, fast_mps = 1000.0 / t.high, 1000.0 / t.low
    return {key("targetType"): tt, key("targetValueOne"): round(slow_mps, 4), key("targetValueTwo"): round(fast_mps, 4), key("zoneNumber"): None}


def to_garmin_workout(session: Session, name_suffix: Optional[str] = None) -> Dict[str, Any]:
    order = [0]
    child = [0]

    def build(nodes: List[Node], child_id: Optional[int]) -> List[Dict[str, Any]]:
        out = []
        for n in nodes:
            order[0] += 1
            if isinstance(n, Repeat):
                child[0] += 1
                my_child = child[0]
                group = {
                    "type": "RepeatGroupDTO",
                    "stepOrder": order[0],
                    "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
                    "numberOfIterations": n.times,
                    "endCondition": END_CONDITIONS["iterations"],
                    "endConditionValue": float(n.times),
                    "smartRepeat": False,
                    "childStepId": my_child,
                }
                group["workoutSteps"] = build(n.steps, my_child)
                out.append(group)
                continue
            type_id, type_key, _ = STEP_TYPES[n.type]
            step: Dict[str, Any] = {
                "type": "ExecutableStepDTO",
                "stepOrder": order[0],
                "stepType": {"stepTypeId": type_id, "stepTypeKey": type_key, "displayOrder": type_id},
                "endCondition": END_CONDITIONS[n.end],
                "endConditionValue": float(n.value) if n.value is not None else None,
                "targetType": NO_TARGET,
            }
            if child_id is not None:
                step["childStepId"] = child_id
            if n.targets:
                step.update(_target_fields(n.targets[0], "", 1))
            if len(n.targets) > 1:
                step.update(_target_fields(n.targets[1], "secondary", 2))
            if n.note:
                step["description"] = n.note
            out.append(step)
        return out

    name = session.title
    if name_suffix:
        name = f"{name} {name_suffix}"
    return {
        "workoutName": name[:60],
        "description": "Created by Training Analytics from the weekly run plan",
        "sportType": RUNNING,
        "estimatedDurationInSecs": estimated_seconds(session),
        "workoutSegments": [{"segmentOrder": 1, "sportType": RUNNING, "workoutSteps": build(session.steps, None)}],
    }


# ------------------------------------------------------------------ back to text (to edit a saved session)
_TYPE_WORD = {"warmup": "Calentamiento", "interval": "Correr", "recovery": "Recuperar", "rest": "Descanso",
              "cooldown": "Enfriamiento"}


def _amount_text(end: str, value: Optional[float]) -> str:
    if end == "lap" or value is None:
        return "libre"
    if end == "time":
        v = int(round(value))
        if v % 60 == 0:
            return f"{v // 60} min"
        if v < 60:
            return f"{v} s"
        return f"{v // 60}:{v % 60:02d}"
    v = float(value)
    if v >= 1000:
        km = v / 1000.0
        return f"{km:g} km"
    return f"{int(round(v))} m"


def _target_text(t: Dict[str, Any]) -> str:
    if t["kind"] == "hr_zone":
        return f"@Z{t['zone']}"
    if t["kind"] == "hr":
        return f"@{int(t['low'])}-{int(t['high'])}ppm"
    return f"@{_fmt_pace(t['low'])}-{_fmt_pace(t['high'])}"


def session_text(d: Dict[str, Any]) -> str:
    """A stored session (session_to_dict output) as text that parse_week reads back the same."""
    lines = []
    when = date.fromisoformat(d["date"]) if d.get("date") else None
    head = f"{when.day}/{when.month}/{when.year} {d.get('title') or 'Run'}" if when else (d.get("title") or "Run")
    lines.append(head)

    def walk(nodes, depth):
        pad = "  " * depth
        for n in nodes:
            if "repeat" in n:
                lines.append(f"{pad}- {n['repeat']}x")
                walk(n["steps"], depth + 1)
                continue
            parts = [_TYPE_WORD.get(n["type"], "Correr"), _amount_text(n["end"], n.get("value"))]
            if n.get("note"):
                parts.append(n["note"])
            parts += [_target_text(t) for t in n.get("targets") or []]
            lines.append(f"{pad}- " + " ".join(parts))

    walk(d.get("steps") or [], 0)
    return "\n".join(lines)
