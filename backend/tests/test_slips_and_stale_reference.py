"""0-rep watch slips don't add sets, and weeks of lighter sessions don't send the weight back up."""

from types import SimpleNamespace

from backend.recommendations.engine import build_suggestion, drop_fatigue_dips
from backend.workouts.sets import set_signature


def _ex(*rows):
    return SimpleNamespace(sets=[SimpleNamespace(set_order=i, weight_kg=w, reps=r, set_type=t, set_type_source=None)
                                 for i, (w, r, t) in enumerate(rows)])


def test_false_start_and_its_warmups_are_not_working_sets():
    ex = _ex((110, 0, "WARMUP"), (250, 0, "ACTIVE"), (130, 8, "ACTIVE"), (190, 10, "ACTIVE"),
             (250, 12, "ACTIVE"), (250, 12, "ACTIVE"), (250, 12, "ACTIVE"), (250, 12, "ACTIVE"))
    assert set_signature(ex) == ([250.0] * 4, [12] * 4)


def test_uncounted_reps_keep_the_set():
    ex = _ex((250, 0, "ACTIVE"), (250, 12, "ACTIVE"), (250, 11, "ACTIVE"))
    assert set_signature(ex) == ([250.0] * 3, [12, 12, 11])


def test_empty_last_set_is_dropped():
    assert set_signature(_ex((95, 10, "ACTIVE"), (95, 10, "ACTIVE"), (95, 0, "ACTIVE"))) == ([95.0] * 2, [10, 10])


def _s(day, w, reps, fatigue="fatigued"):
    return {"date": day, "weight": w, "reps_at_top": reps, "sets": [{"weight": w, "reps": r} for r in reps],
            "working_sets": len(reps), "warmup_sets": 0, "volume": w * sum(reps), "fatigue": fatigue}


CURL = [_s("2026-11-30", 100, [12, 10, 10, 10]), _s("2026-11-23", 95, [10]), _s("2026-11-11", 105, [10]),
        _s("2026-11-04", 95, [10, 10, 10]), _s("2026-10-27", 110, [10, 10, 10, 8], "fresh")]


def test_weeks_of_lighter_sessions_move_the_reference():
    out = build_suggestion(CURL, 10)
    assert out["suggested_weight"] == 100 and out["working_weight"] == 100


def test_one_or_two_lighter_sessions_do_not():
    kept, dropped = drop_fatigue_dips(CURL[:2] + CURL[4:])
    assert kept[0]["weight"] == 110 and len(dropped) == 2
