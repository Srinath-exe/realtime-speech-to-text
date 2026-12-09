"""API tests. Need a Postgres database: DATABASE_URL (a throwaway one, the table is emptied)."""
import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://stt:stt@localhost:5432/stt_test")
os.environ.update(DAILY_SECONDS="120", DAILY_SAVES="5", WRITES_PER_MINUTE="1000")
from app import main  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.portal.call(app.state.db.execute, "TRUNCATE transcripts, usage RESTART IDENTITY")
        main._writes.clear()
        yield c


def test_crud_roundtrip(client):
    r = client.post("/api/transcripts", json={"text": "  मुझे kal ki meeting yaad dilana please  ", "duration_ms": 4200})
    assert r.status_code == 201
    t = r.json()
    assert t["text"] == "मुझे kal ki meeting yaad dilana please"
    assert t["title"] == "मुझे kal ki meeting yaad dilana please"
    assert t["language"] == "hi-IN"

    assert client.get(f"/api/transcripts/{t['id']}").json()["text"] == t["text"]
    assert [x["id"] for x in client.get("/api/transcripts").json()] == [t["id"]]

    r = client.put(f"/api/transcripts/{t['id']}", json={"title": "Reminder"})
    assert r.json()["title"] == "Reminder" and r.json()["text"] == t["text"]

    assert client.delete(f"/api/transcripts/{t['id']}").status_code == 204
    assert client.get(f"/api/transcripts/{t['id']}").status_code == 404
    assert client.delete(f"/api/transcripts/{t['id']}").status_code == 404


def test_search_and_order(client):
    for text in ["first note about cricket", "दूसरा note about chai", "third one"]:
        client.post("/api/transcripts", json={"text": text})
    assert [x["text"] for x in client.get("/api/transcripts").json()][0] == "third one"
    hits = client.get("/api/transcripts", params={"q": "chai"}).json()
    assert [x["text"] for x in hits] == ["दूसरा note about chai"]


def test_long_text_gets_short_title(client):
    t = client.post("/api/transcripts", json={"text": "one two three four five six seven eight nine ten"}).json()
    assert t["title"] == "one two three four five six seven eight…"


def test_validation(client):
    assert client.post("/api/transcripts", json={"text": ""}).status_code == 422
    assert client.post("/api/transcripts", json={"text": "   "}).status_code == 422
    assert client.put("/api/transcripts/999", json={"title": "x"}).status_code == 404


def test_daily_recording_budget(client):
    # 120 s a day plus 60 s grace for the recording that crosses the line.
    assert client.post("/api/transcripts", json={"text": "first", "duration_ms": 100_000}).status_code == 201
    u = client.get("/api/usage").json()
    assert (u["used_seconds"], u["remaining_seconds"], u["saves"]) == (100, 20, 1)
    too_long = client.post("/api/transcripts", json={"text": "far too long", "duration_ms": 90_000})
    assert too_long.status_code == 429 and "minutes of recording" in too_long.json()["detail"]
    assert client.post("/api/transcripts", json={"text": "crosses the line", "duration_ms": 50_000}).status_code == 201
    assert client.get("/api/usage").json()["remaining_seconds"] == 0
    r = client.post("/api/transcripts", json={"text": "one more", "duration_ms": 1_000})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert len(client.get("/api/transcripts").json()) == 2   # rejected saves store nothing


def test_short_duration_is_charged_by_words(client):
    client.post("/api/transcripts", json={"text": " ".join(["shabd"] * 50), "duration_ms": 0})
    assert client.get("/api/usage").json()["used_seconds"] == 20     # 50 words x 0.4 s


def test_daily_save_count(client):
    for i in range(5):
        assert client.post("/api/transcripts", json={"text": f"note {i}"}).status_code == 201
    r = client.post("/api/transcripts", json={"text": "sixth"})
    assert r.status_code == 429 and "saves a day" in r.json()["detail"]


def test_visitors_have_separate_budgets(client):
    for i in range(5):
        client.post("/api/transcripts", json={"text": f"a {i}"}, headers={"X-Real-IP": "10.0.0.1"})
    assert client.post("/api/transcripts", json={"text": "a"}, headers={"X-Real-IP": "10.0.0.1"}).status_code == 429
    assert client.post("/api/transcripts", json={"text": "b"}, headers={"X-Real-IP": "10.0.0.2"}).status_code == 201


def test_writes_per_minute(client, monkeypatch):
    monkeypatch.setattr(main, "WRITES_PER_MINUTE", 3)
    t = client.post("/api/transcripts", json={"text": "x"}).json()
    client.put(f"/api/transcripts/{t['id']}", json={"title": "y"})
    client.put(f"/api/transcripts/{t['id']}", json={"title": "z"})
    r = client.delete(f"/api/transcripts/{t['id']}")
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert client.get("/api/transcripts").status_code == 200        # reading is never limited
