"""Owner-only writes: public reads, protected changes, cron still works, CORS on 401s."""

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from backend import auth


def make_app():
    app = FastAPI()
    app.middleware("http")(auth.owner_only_middleware)
    app.add_middleware(CORSMiddleware, allow_origin_regex=r"https?://.*", allow_credentials=True,
                       allow_methods=["*"], allow_headers=["*"])

    @app.get("/api/calendar/week")
    @app.get("/calendar/week")
    def week():
        return {"ok": True}

    @app.post("/api/sync")
    @app.post("/sync")
    def sync_post():
        return {"synced": True}

    @app.get("/api/sync/cron")
    def cron():
        return {"synced": True}

    @app.get("/api/garmin/workouts/exercise-fixes")
    def fixes():
        return {"ok": True}

    @app.put("/api/exercises/{i}/media")
    def media(i: int):
        return {"ok": True}

    @app.delete("/api/manual-sessions/{i}")
    def delete(i: int):
        return {"ok": True}

    return app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "owner-secret-123")
    monkeypatch.setenv("CRON_SECRET", "vercel-cron-xyz")
    return TestClient(make_app())


OWNER = {"Authorization": "Bearer owner-secret-123"}


def test_anyone_can_read(client):
    assert client.get("/api/calendar/week").status_code == 200
    assert client.get("/calendar/week").status_code == 200


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/sync"), ("POST", "/sync"), ("GET", "/api/sync/cron"),
    ("GET", "/api/garmin/workouts/exercise-fixes"), ("PUT", "/api/exercises/3/media"),
    ("DELETE", "/api/manual-sessions/9"),
])
def test_changes_need_the_owner_key(client, method, path):
    assert client.request(method, path).status_code == 401
    assert client.request(method, path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.request(method, path, headers=OWNER).status_code == 200
    assert client.request(method, path, headers={"X-Admin-Token": "owner-secret-123"}).status_code == 200


def test_vercel_cron_secret_still_works(client):
    assert client.get("/api/sync/cron", headers={"Authorization": "Bearer vercel-cron-xyz"}).status_code == 200


def test_401_keeps_cors_headers_and_preflight_passes(client):
    origin = {"Origin": "https://training-front-drab.vercel.app"}
    r = client.post("/api/sync", headers=origin)
    assert r.status_code == 401
    assert r.headers.get("access-control-allow-origin") == origin["Origin"]
    assert "owner" in r.json()["detail"].lower()
    pre = client.options("/api/sync", headers={**origin, "Access-Control-Request-Method": "POST",
                                               "Access-Control-Request-Headers": "authorization"})
    assert pre.status_code == 200


def test_open_when_no_key_is_configured(monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    c = TestClient(make_app())
    assert c.post("/api/sync").status_code == 200
    assert not auth.protection_enabled()


def test_route_path_normalization():
    assert auth.needs_owner("GET", "/api/sync/") and auth.needs_owner("GET", "/sync")
    assert not auth.needs_owner("GET", "/api/exercises")
    assert not auth.needs_owner("OPTIONS", "/api/sync")
    assert auth.needs_owner("PATCH", "/sets/4")
