"""ExerciseDB media: matching, download/storage, auto-fill after sync."""

import json
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, ExerciseMedia
from backend.media import exercisedb
from backend.workouts.catalog import get_or_create_exercise

GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x00\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"

FAKE = [
    {"exerciseId": "aaa1", "name": "smith bench press", "gifUrl": "https://static.example/aaa1.gif",
     "targetMuscles": ["pectorals"], "equipments": ["smith machine"], "secondaryMuscles": ["triceps"],
     "instructions": ["Step:1 Lie on the bench.", "Step:2 Press."]},
    {"exerciseId": "aaa2", "name": "barbell bench press", "gifUrl": "https://static.example/aaa2.gif",
     "targetMuscles": ["pectorals"], "equipments": ["barbell"]},
    {"exerciseId": "bbb1", "name": "lever seated fly", "gifUrl": "https://static.example/bbb1.gif",
     "targetMuscles": ["pectorals"], "equipments": ["leverage machine"]},
    {"exerciseId": "ccc1", "name": "lever seated hip adduction", "gifUrl": "https://static.example/ccc1.gif",
     "targetMuscles": ["adductors"], "equipments": ["leverage machine"]},
]


def fake_get(url, binary=False):
    if binary:
        return GIF, "image/gif"
    u = urlparse(url)
    if u.path.startswith("/api/v1/exercises/search"):
        q = parse_qs(u.query)["q"][0].lower()
        words = set(q.split())
        hits = [e for e in FAKE if words & set(e["name"].split())]
        return {"success": True, "data": hits}
    ex_id = u.path.rsplit("/", 1)[-1]
    return {"success": True, "data": next((e for e in FAKE if e["exerciseId"] == ex_id), None)}


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(exercisedb, "_get", fake_get)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_score_prefers_same_equipment():
    smith = exercisedb.score_match("Smith Machine Bench Press", "smith bench press", "smith bench press")
    barbell = exercisedb.score_match("Smith Machine Bench Press", "barbell bench press", "smith bench press")
    assert smith > barbell
    assert smith >= 0.9


def test_ensure_media_downloads_and_stores(db):
    ex = get_or_create_exercise(db, "SMITH_MACHINE_BENCH_PRESS", "BENCH_PRESS", display_name="Smith Machine Bench Press")
    row = exercisedb.ensure_media(db, ex)
    assert row.status == "OK"
    assert row.external_id == "aaa1"
    assert row.data == GIF
    info = exercisedb.media_info(row)
    assert info["target_muscles"] == ["pectorals"]
    assert len(info["instructions"]) == 2


def test_fill_missing_media_handles_new_exercises_and_not_found(db):
    get_or_create_exercise(db, "PEC_DECK", "FLYE", display_name="Pec Deck")
    get_or_create_exercise(db, "HIP_ADDUCTION", "HIP", display_name="Hip Adduction")
    get_or_create_exercise(db, "MYSTERY_MOVE", "OTHER", display_name="Mystery Move")
    out = exercisedb.fill_missing_media(db)
    assert out["checked"] == 3 and out["found"] == 2 and out["remaining"] == 0
    statuses = {r.external_name or r.status for r in db.query(ExerciseMedia).all()}
    assert {"lever seated fly", "lever seated hip adduction", "NOT_FOUND"} == statuses
    # second run: nothing left to do (NOT_FOUND is retried only after a few days)
    assert exercisedb.fill_missing_media(db)["checked"] == 0


def test_user_choice_is_locked(db):
    ex = get_or_create_exercise(db, "BARBELL_BENCH_PRESS", "BENCH_PRESS", display_name="Barbell Bench Press")
    row = exercisedb.set_media_by_external_id(db, ex, "aaa1")
    assert row.locked and row.external_id == "aaa1"
    again = exercisedb.ensure_media(db, ex)
    assert again.external_id == "aaa1"  # not replaced by the automatic match
