"""
WhatsApp summaries of runs (to send to the coach)
=================================================
* One run: totals, then km by km (pace + HR). Interval runs: warm-up, each fast
  rep with its recovery, the reps' average and the best one, cool-down.
* One week: every run of the week (Monday-Sunday) one after the other, plus the
  data a coach wants: where he usually runs (HR + pace), his easy zone, his
  fastest stretch, max HR and how the kms split across HR zones.
WhatsApp formatting: *bold*, _italic_.
"""

import json
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session, selectinload

from ..database.models import Activity, RunningActivity

DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
EFFORT_ES = {"easy": "suave para ti", "moderate": "moderado", "hard": "duro para ti"}
TYPE_ES = {"easy": "Rodaje", "intervals": "Intervalos", "tempo": "Tempo", "long": "Fondo", "race": "Competencia"}


def _pace(sec_km: Optional[float]) -> str:
    if not sec_km:
        return "-"
    s = int(round(sec_km))
    return f"{s // 60}:{s % 60:02d}"


def _dur(sec: Optional[float]) -> str:
    if not sec:
        return "-"
    s = int(round(sec))
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _dist(m: float) -> str:
    return f"{m / 1000:.2f} km" if m >= 1000 else f"{int(round(m))} m"


def _day(d: date) -> str:
    return f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def _metrics(a: Activity) -> Dict[str, Any]:
    try:
        return json.loads(a.metrics_json) if a.metrics_json else {}
    except ValueError:
        return {}


def _laps(a: Activity) -> List[Dict[str, Any]]:
    out = []
    for s in (a.running.splits if a.running else []) or []:
        if (s.distance_meters or 0) < 50 or not s.duration_seconds:
            continue
        pace = s.pace_sec_km or (s.duration_seconds / (s.distance_meters / 1000.0))
        out.append({"m": float(s.distance_meters), "sec": float(s.duration_seconds), "pace": float(pace),
                    "hr": s.average_hr, "max": s.max_hr})
    return out


def _is_intervals(laps: List[Dict[str, Any]], analysis: Optional[Dict[str, Any]]) -> bool:
    if analysis and analysis.get("type") == "intervals":
        return True
    if len(laps) < 5:
        return False
    med = median(l["pace"] for l in laps)
    fast = [l for l in laps if l["pace"] <= med * 0.92]
    return len(fast) >= 2 and any(l["m"] % 1000 != 0 for l in laps)  # auto-km laps are not intervals


def _intervals_lines(laps: List[Dict[str, Any]]) -> List[str]:
    med = median(l["pace"] for l in laps)
    fast_idx = [i for i, l in enumerate(laps) if l["pace"] <= med * 0.92]
    first, last = fast_idx[0], fast_idx[-1]
    lines: List[str] = []

    def block(name: str, part: List[Dict[str, Any]]) -> None:
        if not part:
            return
        m = sum(l["m"] for l in part)
        sec = sum(l["sec"] for l in part)
        hrs = [l["hr"] for l in part if l["hr"]]
        lines.append(f"{name}: {_dist(m)} · {_dur(sec)} ({_pace(sec / (m / 1000))}/km)"
                     + (f" · {round(sum(hrs) / len(hrs))} ppm" if hrs else ""))

    block("🔥 Calentamiento", laps[:first])
    lines.append("⚡ *Series*")
    n = 0
    reps = []
    i = first
    while i <= last:
        l = laps[i]
        if i in fast_idx:
            n += 1
            reps.append((n, l))
            row = f"{n}) {_dist(l['m'])} en {_dur(l['sec'])} ({_pace(l['pace'])}/km)"
            if l["hr"]:
                row += f" · {l['hr']} ppm" + (f" (máx {l['max']})" if l.get("max") else "")
            rec = []
            j = i + 1
            while j <= last and j not in fast_idx:
                rec.append(laps[j])
                j += 1
            if rec:
                rm, rs = sum(r["m"] for r in rec), sum(r["sec"] for r in rec)
                rh = [r["hr"] for r in rec if r["hr"]]
                row += f"\n    ↳ rec {_dist(rm)} · {_dur(rs)}" + (f" · {round(sum(rh) / len(rh))} ppm" if rh else "")
            lines.append(row)
            i = j
        else:
            i += 1
    if reps:
        m = sum(l["m"] for _, l in reps)
        sec = sum(l["sec"] for _, l in reps)
        hrs = [l["hr"] for _, l in reps if l["hr"]]
        best_n, best = min(reps, key=lambda x: x[1]["pace"])
        lines.append(f"📊 Promedio series: {_pace(sec / (m / 1000))}/km" + (f" · {round(sum(hrs) / len(hrs))} ppm" if hrs else "")
                     + f" · mejor: #{best_n} a {_pace(best['pace'])}/km")
    block("🧊 Enfriamiento", laps[last + 1:])
    return lines


def run_text(a: Activity, analysis: Optional[Dict[str, Any]] = None) -> str:
    r = a.running
    dist = (r.distance_meters if r else 0.0) or 0.0
    when = a.start_time_local
    kind = TYPE_ES.get((analysis or {}).get("type") or "", "Carrera")
    lines = [f"🏃 *{a.activity_name or 'Carrera'}* — {_day(when.date())}"]
    pace = r.average_pace_sec_km if r and r.average_pace_sec_km else ((a.duration_seconds or 0) / (dist / 1000) if dist else None)
    lines.append(f"📏 {_dist(dist)} · ⏱ {_dur(a.moving_duration_seconds or a.duration_seconds)} · ⚡ {_pace(pace)}/km")
    if a.average_hr:
        lines.append(f"❤️ {a.average_hr} ppm promedio" + (f" · {a.max_hr} máx" if a.max_hr else ""))
    extra = []
    if r and r.elevation_gain:
        extra.append(f"⛰ +{int(round(r.elevation_gain))} m")
    if r and r.avg_cadence:
        extra.append(f"👣 {int(round(r.avg_cadence))} pasos/min")
    m = _metrics(a)
    if a.aerobic_te:
        extra.append(f"TE aeróbico {a.aerobic_te:.1f}")
    if m.get("vO2MaxValue"):
        extra.append(f"VO2máx {int(m['vO2MaxValue'])}")
    if extra:
        lines.append(" · ".join(extra))
    if analysis:
        lines.append(f"_Tipo: {kind.lower()} · esfuerzo {EFFORT_ES.get(analysis.get('effort'), '')}_")

    laps = _laps(a)
    if laps and _is_intervals(laps, analysis):
        lines += _intervals_lines(laps)
    elif laps:
        lines.append("📍 *Parciales*")
        km = 0.0
        for l in laps:
            km += l["m"] / 1000
            label = f"Km {int(round(km))}" if abs(l["m"] - 1000) < 30 else f"{_dist(l['m'])}"
            lines.append(f"{label} · {_pace(l['pace'])}/km" + (f" · {l['hr']} ppm" if l["hr"] else ""))
    return "\n".join(lines)


# ------------------------------------------------------------------ week
def _runs_between(db: Session, start: date, end: date) -> List[Activity]:
    return (
        db.query(Activity)
        .options(selectinload(Activity.running).selectinload(RunningActivity.splits))
        .filter(Activity.activity_type == "RUNNING")
        .filter(Activity.start_time_local >= datetime.combine(start, datetime.min.time()))
        .filter(Activity.start_time_local < datetime.combine(end + timedelta(days=1), datetime.min.time()))
        .order_by(Activity.start_time_local.asc())
        .all()
    )


def _pct(vals: List[float], q: float) -> float:
    v = sorted(vals)
    return v[min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))]


def week_text(db: Session, any_day: date) -> Dict[str, Any]:
    from .effort import analyze_many
    from .targets import runner_profile, zone

    start = any_day - timedelta(days=any_day.weekday())
    end = start + timedelta(days=6)
    runs = _runs_between(db, start, end)
    head = f"📅 *Resumen de carrera — semana {start.day} {MONTHS[start.month - 1]} – {end.day} {MONTHS[end.month - 1]}*"
    if not runs:
        return {"start": start.isoformat(), "end": end.isoformat(), "runs": 0, "text": head + "\n\nSin carreras esta semana."}
    analysis = analyze_many(db, runs)
    dist = sum((a.running.distance_meters if a.running else 0) or 0 for a in runs)
    secs = sum((a.moving_duration_seconds or a.duration_seconds or 0) for a in runs)
    hr_w = [(a.average_hr, a.moving_duration_seconds or a.duration_seconds or 0) for a in runs if a.average_hr]
    avg_hr = round(sum(h * s for h, s in hr_w) / sum(s for _, s in hr_w)) if hr_w else None
    prev = _runs_between(db, start - timedelta(days=7), start - timedelta(days=1))
    prev_km = sum((a.running.distance_meters if a.running else 0) or 0 for a in prev) / 1000

    lines = [head, "",
             f"🏃 {len(runs)} carreras · 📏 {dist / 1000:.1f} km · ⏱ {_dur(secs)}",
             f"⚡ Ritmo promedio {_pace(secs / (dist / 1000)) if dist else '-'}/km" + (f" · ❤️ {avg_hr} ppm promedio" if avg_hr else "")]
    if prev_km:
        ch = (dist / 1000 - prev_km) / prev_km * 100
        lines.append(f"📈 vs semana anterior: {prev_km:.1f} km → {dist / 1000:.1f} km ({ch:+.0f}%)")
    for a in runs:
        lines += ["", "━━━━━━━━━━", run_text(a, analysis.get(a.id))]

    # ---------------- for the coach
    laps = [(a, l) for a in runs for l in _laps(a)]
    km_laps = [l for _, l in laps if l["m"] >= 800 and l["hr"]]
    lines += ["", "━━━━━━━━━━", "📊 *Datos para la entrenadora*"]
    if km_laps:
        hrs = [l["hr"] for l in km_laps]
        paces = [l["pace"] for l in km_laps]
        lines.append(f"• Donde más corre (50% central de los km): {int(_pct(hrs, .25))}–{int(_pct(hrs, .75))} ppm "
                     f"a {_pace(_pct(paces, .25))}–{_pace(_pct(paces, .75))}/km")
    prof = runner_profile(db, end if end <= date.today() else date.today())
    easy = zone(prof, "easy")
    if easy:
        txt = f"• Zona fácil estimada (Z2): {easy[0]}–{easy[1]} ppm"
        if prof["fit"]:
            f = prof["fit"]
            txt += f" ≈ {_pace(f['a'] + f['b'] * easy[1])}–{_pace(f['a'] + f['b'] * easy[0])}/km"
        lines.append(txt)
    fast = [(a, l) for a, l in laps if l["m"] >= 200]
    if fast:
        a, l = min(fast, key=lambda x: x[1]["pace"])
        lines.append(f"• Ritmo más rápido: {_pace(l['pace'])}/km durante {_dist(l['m'])}"
                     + (f" a {l['hr']} ppm" if l["hr"] else "") + f" ({_day(a.start_time_local.date())})")
    mx = max((a.max_hr or 0) for a in runs)
    lines.append(f"• FC máx de la semana: {mx} ppm · FC máx de referencia: {int(prof['hr_max']) if prof['hr_max'] else '-'} · "
                 f"FC reposo: {int(prof['hr_rest'])} ppm")
    vo2 = [(_metrics(a).get("vO2MaxValue")) for a in runs if _metrics(a).get("vO2MaxValue")]
    if vo2:
        lines.append(f"• VO2máx (Garmin): {int(vo2[-1])}")
    if km_laps and prof["hr_max"]:
        rest, top = prof["hr_rest"], prof["hr_max"]
        lt = prof.get("threshold")  # zones from the threshold when the watch has measured it
        z3_from, z4_from = (0.87 * lt, 0.94 * lt) if lt else (rest + 0.72 * (top - rest), rest + 0.82 * (top - rest))
        z12 = sum(1 for l in km_laps if l["hr"] < z3_from)
        z3 = sum(1 for l in km_laps if z3_from <= l["hr"] < z4_from)
        z45 = len(km_laps) - z12 - z3
        n = len(km_laps)
        lines.append(f"• Km por zona de FC: Z1-2 {round(z12 * 100 / n)}% · Z3 {round(z3 * 100 / n)}% · Z4-5 {round(z45 * 100 / n)}%")
    return {"start": start.isoformat(), "end": end.isoformat(), "runs": len(runs), "text": "\n".join(lines)}


def activity_text(db: Session, activity_id: int) -> Optional[str]:
    from .effort import analyze_many

    a = (
        db.query(Activity).options(selectinload(Activity.running).selectinload(RunningActivity.splits))
        .filter(Activity.id == activity_id, Activity.activity_type == "RUNNING").first()
    )
    if a is None:
        return None
    return run_text(a, analyze_many(db, [a]).get(a.id))
