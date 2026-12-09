"""API tests. Need a Postgres database: DATABASE_URL (a throwaway one, the table is emptied)."""
import os

import io
import wave

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

os.environ.setdefault("DATABASE_URL", "postgresql://stt:stt@localhost:5432/stt_test")
os.environ.update(DAILY_SECONDS="120", DAILY_SAVES="5", WRITES_PER_MINUTE="1000", STT_ENGINE="echo")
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


SECOND = b"\x00\x00" * 16000   # one second of 16 kHz 16-bit silence


def stream(ws, seconds: float, chunk: float = 0.25):
    for _ in range(int(seconds / chunk)):
        ws.send_bytes(SECOND[: int(len(SECOND) * chunk)])


def drain(ws) -> list[dict]:
    events = []
    while True:
        ev = ws.receive_json()
        events.append(ev)
        if ev["type"] in ("done", "error"):
            return events


def test_live_transcription_streams_words_and_charges_seconds(client):
    with client.websocket_connect("/ws/transcribe") as ws:
        assert ws.receive_json() == {"type": "ready"}
        stream(ws, 3)
        ws.send_text("stop")
        events = drain(ws)
    words = [e["text"] for e in events if e["type"] == "transcript"]
    assert "".join(words) == "shabd shabd shabd "
    assert events[-1] == {"type": "done", "seconds": 3.0}
    assert client.get("/api/usage").json()["used_seconds"] == 3


def test_recording_stops_when_minutes_run_out(client):
    client.portal.call(main.spend_seconds, main.client_id_for_tests("testclient"), 118)
    with client.websocket_connect("/ws/transcribe") as ws:
        ws.receive_json()
        stream(ws, 5)
        events = drain(ws)
    assert {"type": "limit"} in events and events[-1]["seconds"] == 2.0
    assert client.get("/api/usage").json()["remaining_seconds"] == 0
    with client.websocket_connect("/ws/transcribe") as ws:   # no minutes left: refused
        ev = ws.receive_json()
        assert ev["type"] == "error" and "Daily limit" in ev["message"]
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4429


def test_one_live_recording_per_visitor(client):
    with client.websocket_connect("/ws/transcribe") as first:
        assert first.receive_json()["type"] == "ready"
        with client.websocket_connect("/ws/transcribe") as second:
            assert "another tab" in second.receive_json()["message"]
        first.send_text("stop")
        assert drain(first)[-1]["type"] == "done"


def test_read_aloud_is_a_wav(client):
    if not main.tts.available():
        pytest.skip("Piper voices not downloaded")
    t = client.post("/api/transcripts", json={"text": "नमस्ते, this is a test."}).json()
    r = client.get(f"/api/transcripts/{t['id']}/speech")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    w = wave.open(io.BytesIO(r.content))
    assert w.getframerate() == 22050 and w.getnframes() / w.getframerate() > 1
    assert client.get("/api/transcripts/999/speech").status_code == 404


def test_config_names_the_engines(client):
    assert client.get("/api/config").json()["stt"] == "echo (test)"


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
