"""
Exercise media: catalog loading, matching against REAL catalog rows, download/storage,
manual choice. The network is faked; the data shapes are copied from the live APIs
(oss.exercisedb.dev V1 and yuhonas/free-exercise-db, Oct 2026).
"""

import base64
import json
import os
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base, ExerciseMedia, MediaCatalog
from backend.media import matching, providers, service
from backend.workouts.catalog import get_or_create_exercise

HERE = os.path.dirname(__file__)
GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x00\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
# smallest valid JPEG header with a SOF0 of 850x567
JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffc0001108023703520301220002110103110100ffd9")


def _exercisedb_rows():
    rows = []
    with open(os.path.join(HERE, "fixtures", "exercisedb_sample.txt"), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            ext, name, equip, target = line.split("|")
            rows.append({
                "exerciseId": ext,
                "name": name,
                "gifUrl": f"https://static.exercisedb.dev/media/{ext}.gif",
                "bodyParts": ["chest"],
                "equipments": equip.split("/"),
                "targetMuscles": [target],
                "secondaryMuscles": ["triceps"],
                "instructions": ["Step:1 Get in position.", "Step:2 Do the movement."],
            })
    return rows


EXDB = _exercisedb_rows()
FREEDB = [
    {"id": "Plank", "name": "Plank", "equipment": "body only", "primaryMuscles": ["abdominals"],
     "secondaryMuscles": [], "instructions": ["Get into a prone position.", "Hold."],
     "images": ["Plank/0.jpg", "Plank/1.jpg"]},
    {"id": "Face_Pull", "name": "Face Pull", "equipment": "cable", "primaryMuscles": ["shoulders"],
     "secondaryMuscles": ["middle back"], "instructions": ["Pull to your face."],
     "images": ["Face_Pull/0.jpg", "Face_Pull/1.jpg"]},
    {"id": "Glute_Kickback", "name": "Glute Kickback", "equipment": "body only", "primaryMuscles": ["glutes"],
     "secondaryMuscles": ["hamstrings"], "instructions": ["Kick back."],
     "images": ["Glute_Kickback/0.jpg", "Glute_Kickback/1.jpg"]},
    {"id": "Barbell_Hip_Thrust", "name": "Barbell Hip Thrust", "equipment": "barbell", "primaryMuscles": ["glutes"],
     "secondaryMuscles": ["hamstrings"], "instructions": ["Thrust."],
     "images": ["Barbell_Hip_Thrust/0.jpg", "Barbell_Hip_Thrust/1.jpg"]},
    {"id": "Butterfly", "name": "Butterfly", "equipment": "machine", "primaryMuscles": ["chest"],
     "secondaryMuscles": [], "instructions": ["Squeeze."], "images": ["Butterfly/0.jpg", "Butterfly/1.jpg"]},
]


# these really are 404 on static.exercisedb.dev (Oct 2026)
DEAD_GIFS = {"A3P4O0R", "AwAIlSo", "4H86mXM"}


class FakeNet:
    """Imitates both APIs, including ExerciseDB's 25-per-page cursor pagination."""

    def __init__(self, fail_exercisedb_after_pages=None):
        self.calls = []
        self.fail_after = fail_exercisedb_after_pages

    def __call__(self, url, binary=False, retries=1):
        self.calls.append(url)
        u = urlparse(url)
        if binary:
            if any(d in url for d in DEAD_GIFS):
                raise providers.ProviderError("HTTP 404 from static.exercisedb.dev", status=404)
            return (GIF, "image/gif") if url.endswith(".gif") else (JPEG, "image/jpeg")
        if u.netloc == "raw.githubusercontent.com":
            return FREEDB
        if u.path == "/api/v1/exercises":
            pages = sum(1 for c in self.calls if urlparse(c).path == "/api/v1/exercises")
            if self.fail_after is not None and pages > self.fail_after:
                raise providers.ProviderError("HTTP 503 from oss.exercisedb.dev")
            q = parse_qs(u.query)
            assert int(q["limit"][0]) <= 25
            after = q.get("after", [None])[0]
            start = 0 if after is None else [r["exerciseId"] for r in EXDB].index(after) + 1
            page = EXDB[start:start + 25]
            has_next = start + 25 < len(EXDB)
            return {"success": True, "meta": {"total": len(EXDB), "hasNextPage": has_next,
                                              "nextCursor": page[-1]["exerciseId"] if has_next else None},
                    "data": page}
        if u.path.startswith("/api/v1/exercises/"):
            ext = u.path.rsplit("/", 1)[-1]
            return {"success": True, "data": next((r for r in EXDB if r["exerciseId"] == ext), None)}
        raise AssertionError(f"unexpected URL {url}")


@pytest.fixture
def net(monkeypatch):
    fake = FakeNet()
    monkeypatch.setattr(providers, "_get", fake)
    monkeypatch.setattr(service, "PAGE_PAUSE_S", 0)
    monkeypatch.setattr(service, "DOWNLOAD_PAUSE_S", 0)
    service._invalidate_catalog_cache()
    service.invalidate_versions()
    return fake


@pytest.fixture
def db(net):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _ex(db, display_name):
    key = display_name.upper().replace(" ", "_").replace("-", "_")
    return get_or_create_exercise(db, key, "OTHER", display_name=display_name)


# ------------------------------------------------------------------ matching (pure)
@pytest.mark.parametrize("ours,expected", [
    ("Smith Machine Bench Press", "smith bench press"),          # not "smith leg press"
    ("Barbell Biceps Curl", "barbell curl"),                     # not "(with arm blaster)"
    ("Incline Dumbbell Flye", "dumbbell incline fly"),           # flye == fly, incline must agree
    ("Seated Calf Extension", "Machine Seated Calf Raise"),
    ("Weighted Leg Extensions", "Machine Leg Extension"),        # weighted != band
    ("Pec Deck", "Machine Seated Fly"),
    ("Reverse Pec Deck", "Machine Seated Reverse Fly"),
    ("Triceps Pressdown", "cable pushdown"),
    ("Standing Dumbbell Biceps Curl", "dumbbell standing biceps curl"),
    ("Hip Adduction", "Machine Seated Hip Adduction"),
    ("Pull Up", "pull-up"),
    ("Barbell Row", "barbell bent over row"),                    # not "barbell upright row" (shoulders)
    ("Barbell Bent Over Row", "barbell bent over row"),
])
def test_auto_match_on_real_catalog_rows(ours, expected):
    rows = [(r["exerciseId"], r["name"], "/".join(r["equipments"])) for r in EXDB]
    best = matching.rank(ours, rows, 1)[0]
    assert best[1][1] == expected
    assert best[0] >= service.MIN_SCORE


def test_matcher_rejects_wrong_movements():
    assert matching.score("Leg Curl", "Machine Leg Extension") == 0.0
    assert matching.score("Smith Machine Bench Press", "barbell bench press", "barbell") < service.MIN_SCORE
    assert matching.score("Incline Dumbbell Bench Press", "dumbbell bench press", "dumbbell") < service.MIN_SCORE


def test_no_pin_uses_a_different_drawing_style():
    # the user wants every demo in ExerciseDB's style when ExerciseDB has something usable
    assert all(src == "exercisedb" for src, _ in matching.PINNED.values())


def test_every_pin_points_to_a_known_entry():
    known = {("exercisedb", r["exerciseId"]) for r in EXDB} | {("freedb", r["id"]) for r in FREEDB}
    missing = [k for k, v in matching.PINNED.items() if v not in known]
    assert missing == []


# ------------------------------------------------------------------ catalog
def test_catalog_loads_in_resumable_steps(db, net):
    net.fail_after = 2  # ExerciseDB dies after 2 pages (503 / Cloudflare)
    st = service.refresh_catalog(db, deadline=float("inf"))
    assert st["freedb"]["complete"] and st["freedb"]["rows"] == len(FREEDB)
    assert not st["exercisedb"]["complete"] and st["exercisedb"]["rows"] == 50
    assert "errors" in st

    net.fail_after = None  # next call resumes from the saved cursor
    st = service.refresh_catalog(db, deadline=float("inf"))
    assert st["ready"] and st["exercisedb"]["rows"] == len(EXDB)
    first_pages = [c for c in net.calls if "after=" not in c and c.endswith("limit=25")]
    assert len(first_pages) == 1  # the first page was not downloaded again


# ------------------------------------------------------------------ fill + storage
def test_fill_stores_gifs_and_photo_animations(db, net):
    for name in ["Smith Machine Bench Press", "Butterfly", "Face Pull", "Triceps Pressdown",
                 "Seated Tibialis Raise machine", "Lateral Lunge With Kettlebell Twist"]:
        _ex(db, name)
    out = service.fill_missing_media(db, max_items=20, time_budget_s=60)
    assert out["catalog"]["ready"]
    assert out["checked"] == 6 and out["remaining"] == 0 and not out["more"]

    rows = {r.external_name or r.status: r for r in db.query(ExerciseMedia).all()}
    smith = rows["smith bench press"]
    assert smith.source == "exercisedb" and smith.data == GIF and smith.content_type == "image/gif"
    assert json.loads(smith.instructions)[0].startswith("Step:1")

    photos = rows["Butterfly"]  # only in free-exercise-db: 2 photos -> animated SVG
    assert photos.source == "freedb" and photos.content_type == "image/svg+xml"
    svg = photos.data.decode()
    assert svg.count("<image") == 2 and "@keyframes" in svg and 'viewBox="0 0 850 567"' in svg
    assert base64.b64encode(JPEG).decode() in svg

    assert rows["cable standing rear delt row (with rope)"].source == "exercisedb"  # Face Pull pin
    assert "cable pushdown" in rows
    statuses = sorted(r.status for r in db.query(ExerciseMedia).all())
    assert statuses.count("NOT_FOUND") == 2  # tibialis + the made-up one keep their old picture

    # nothing left: a second run does no work
    assert service.fill_missing_media(db)["checked"] == 0


def test_freedb_fallback_when_exercisedb_has_nothing_close(db, net):
    ex = _ex(db, "Butterfly")  # only free-exercise-db calls the pec deck "Butterfly"
    service.refresh_catalog(db, deadline=float("inf"))
    row = service.ensure_media(db, ex)
    assert row.status == "OK" and row.source == "freedb" and row.external_id == "Butterfly"


def test_nothing_is_guessed_while_catalog_is_incomplete(db, net):
    net.fail_after = 2  # ExerciseDB dies after 2 pages: only the first 50 rows are loaded
    pinned = _ex(db, "Barbell Bench Press")   # pinned, and its row is in the first page
    unpinned = _ex(db, "Cable Lateral Raise Variation")
    out = service.fill_missing_media(db, max_items=10, time_budget_s=60)
    assert not out["catalog"]["ready"] and out["more"]
    assert db.query(ExerciseMedia).filter_by(exercise_id=pinned.id).one().status == "OK"
    assert db.query(ExerciseMedia).filter_by(exercise_id=unpinned.id).first() is None


def test_user_choice_is_locked_and_survives_refill(db, net):
    ex = _ex(db, "Barbell Bench Press")
    service.refresh_catalog(db, deadline=float("inf"))
    row = service.set_media_choice(db, ex, "3TZduzM", "exercisedb")
    assert row.locked and row.external_id == "3TZduzM"
    assert service.ensure_media(db, ex).external_id == "3TZduzM"
    service.fill_missing_media(db)
    assert db.query(ExerciseMedia).filter_by(exercise_id=ex.id).one().external_id == "3TZduzM"


def test_picker_search_uses_local_catalog(db, net):
    service.refresh_catalog(db, deadline=float("inf"))
    calls_before = len(net.calls)
    res = service.search_candidates(db, "face pull")
    assert len(net.calls) == calls_before  # no API call
    names = [r["name"] for r in res]
    assert names[0] == "Face Pull" and res[0]["source"] == "freedb"
    assert res[0]["gif_url"].endswith("/exercises/Face_Pull/0.jpg")


def test_jpeg_size_parser():
    assert providers.jpeg_size(JPEG) == (850, 567)
    assert providers.jpeg_size(b"not a jpeg") is None


def test_dead_gif_falls_back_to_next_match_and_is_remembered(db, net):
    ex = _ex(db, "Seated Cable Row")  # not pinned; two catalog entries, one with a dead GIF
    service.refresh_catalog(db, deadline=float("inf"))
    row = service.ensure_media(db, ex)
    assert row.status == "OK" and row.external_id == "fUBheHs"
    dead = db.query(MediaCatalog).filter_by(source="exercisedb", external_id="A3P4O0R").one()
    assert dead.media_url is None and "404" in json.loads(dead.details_json)["broken"]
    # a catalog refresh doesn't resurrect it, and the picker hides it
    service.refresh_catalog(db, deadline=float("inf"), reset=True)
    assert db.query(MediaCatalog).filter_by(external_id="A3P4O0R").one().media_url is None
    assert all(c["external_id"] != "A3P4O0R" for c in service.search_candidates(db, "cable seated row"))


def test_choosing_a_dead_gif_gives_a_clear_error(db, net):
    ex = _ex(db, "Leg Press")
    service.refresh_catalog(db, deadline=float("inf"))
    with pytest.raises(ValueError, match="no longer exists"):
        service.set_media_choice(db, ex, "4H86mXM", "exercisedb")
