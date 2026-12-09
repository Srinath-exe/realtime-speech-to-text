"""API tests. Need a Postgres database: DATABASE_URL (a throwaway one, the table is emptied)."""
import os

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "postgresql://stt:stt@localhost:5432/stt_test")
from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.portal.call(app.state.db.execute, "TRUNCATE transcripts RESTART IDENTITY")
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
