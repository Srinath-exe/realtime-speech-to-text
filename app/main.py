"""Speech to Text: FastAPI backend.

  /ws/transcribe          WebSocket: the browser streams microphone audio (16 kHz PCM), the server streams it to the
                          speech engine (open-source Whisper on our GPU, app/stt.py) and sends the words back as they
                          are recognised, with per-utterance timings.
  /ws/converse            WebSocket: the same audio in, and a spoken conversation back (app/converse.py): what the user
                          said, the LLM's reply as it's written, its voice as PCM frames, and latency per turn.
  /api/transcripts        REST CRUD over the transcripts table in PostgreSQL.
  /api/transcripts/{id}/speech   the transcript read aloud by Piper, an open-source TTS running here (app/tts.py).

Fair use: each visitor (a salted hash of the IP that changes every day, so no address is stored) gets a daily budget of
streamed minutes and saves, plus a per-minute cap on writes. See "Credits and rate limits" below.
"""
import asyncio
import hashlib
import logging
import math
import os
import secrets
import time
from typing import Literal
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from starlette.requests import HTTPConnection
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import converse, stt, tts

log = logging.getLogger("app")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://stt:stt@localhost:5432/stt")
STATIC = Path(__file__).parent / "static"

SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
    id          SERIAL PRIMARY KEY,
    title       TEXT        NOT NULL,
    text        TEXT        NOT NULL,
    language    TEXT        NOT NULL DEFAULT 'hi-IN',
    duration_ms INTEGER     NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE transcripts ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'transcript';
CREATE INDEX IF NOT EXISTS transcripts_created_idx ON transcripts (created_at DESC);
CREATE TABLE IF NOT EXISTS usage (
    day     DATE    NOT NULL,
    client  TEXT    NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    saves   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, client)
);
"""

COLUMNS = "id, kind, title, text, language, duration_ms, created_at, updated_at"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with app.state.db.acquire() as con:
        await con.execute(SCHEMA)
    if os.getenv("WHISPER_LOCAL_MODEL"):   # load the CPU speech model now, not on the first phrase
        asyncio.get_running_loop().run_in_executor(None, stt.local_model)
    if tts.available():   # load both Piper voices now, not on the first reply (about 1 s)
        asyncio.get_running_loop().run_in_executor(None, tts.pcm, "नमस्ते hello")
    yield
    await app.state.db.close()


# ---------- credits and rate limits ----------
DAILY_SECONDS = int(os.getenv("DAILY_SECONDS", 600))         # audio a visitor can stream per day (10 min)
DAILY_SAVES = int(os.getenv("DAILY_SAVES", 30))              # transcripts a visitor can save per day
WRITES_PER_MINUTE = int(os.getenv("WRITES_PER_MINUTE", 20))  # create / edit / delete / read-aloud requests per minute
MAX_RECORDING_SECONDS = int(os.getenv("MAX_RECORDING_SECONDS", 300))  # one recording
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", 5))             # live recordings at once, all visitors together
TAIL_SECONDS = 30.0         # after stop, the longest we wait for the engine's last words (a GPU may still be waking)
SALT = os.getenv("RATE_SALT") or secrets.token_hex(16)
_writes: dict[str, deque] = defaultdict(deque)


def today() -> date:
    return datetime.now(timezone.utc).date()


def seconds_to_reset() -> int:
    now = datetime.now(timezone.utc)
    return int((datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc) - now).total_seconds()) + 1


def client_id(request: HTTPConnection) -> str:
    """Who is asking: nginx sets X-Real-IP to the connecting address (it can't be spoofed through the proxy)."""
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
    return hashlib.sha256(f"{SALT}|{today()}|{ip}".encode()).hexdigest()[:32]


def client_id_for_tests(ip: str) -> str:
    return hashlib.sha256(f"{SALT}|{today()}|{ip}".encode()).hexdigest()[:32]


def write_limit(request: Request) -> str:
    """Sliding one-minute window per visitor (in memory: the app runs as one process)."""
    who = client_id(request)
    hits, now = _writes[who], time.monotonic()
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= WRITES_PER_MINUTE:
        raise HTTPException(429, "Too many changes in a minute. Please wait a moment.",
                            headers={"Retry-After": str(int(60 - (now - hits[0])) + 1)})
    hits.append(now)
    return who


_sessions: set[str] = set()   # visitors with a live recording (one each)


async def spend_seconds(who: str, seconds: int) -> None:
    await app.state.db.execute(
        """INSERT INTO usage (day, client, seconds) VALUES ($1, $2, LEAST($3::int, $4::int))
           ON CONFLICT (day, client) DO UPDATE SET seconds = LEAST($3::int, usage.seconds + $4::int)""",
        today(), who, DAILY_SECONDS, seconds)


async def usage_of(who: str) -> dict:
    row = await app.state.db.fetchrow("SELECT seconds, saves FROM usage WHERE day = $1 AND client = $2", today(), who)
    used, saves = (row["seconds"], row["saves"]) if row else (0, 0)
    return {"used_seconds": used, "limit_seconds": DAILY_SECONDS, "remaining_seconds": max(0, DAILY_SECONDS - used),
            "saves": saves, "limit_saves": DAILY_SAVES, "resets_in_seconds": seconds_to_reset()}


# ROOT_PATH: the path prefix when served behind a proxy (e.g. /stt), so the /docs page finds its OpenAPI schema.
app = FastAPI(title="Speech to Text", lifespan=lifespan, root_path=os.getenv("ROOT_PATH", ""))


Kind = Literal["transcript", "conversation"]   # a conversation's text is one "You: …" / "Bolo: …" line per turn


class TranscriptIn(BaseModel):
    kind: Kind = "transcript"
    text: str = Field(min_length=1, max_length=20000)
    title: str | None = Field(default=None, max_length=200)
    language: str = Field(default="hi-IN", max_length=20)
    duration_ms: int = Field(default=0, ge=0, le=24 * 3600 * 1000)


class TranscriptUpdate(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=20000)
    title: str | None = Field(default=None, min_length=1, max_length=200)


class Transcript(BaseModel):
    id: int
    kind: Kind
    title: str
    text: str
    language: str
    duration_ms: int
    created_at: datetime
    updated_at: datetime


def default_title(text: str) -> str:
    text = text.split("\n")[0].removeprefix("You: ")   # a conversation: its first question
    words = text.split()
    return " ".join(words[:8]) + ("…" if len(words) > 8 else "")


@app.get("/api/health")
async def health():
    async with app.state.db.acquire() as con:
        await con.fetchval("SELECT 1")
    return {"ok": True}


@app.get("/api/transcripts", response_model=list[Transcript])
async def list_transcripts(q: str | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    sql = f"SELECT {COLUMNS} FROM transcripts"
    args: list = []
    if q:
        args.append(f"%{q}%")
        sql += " WHERE title ILIKE $1 OR text ILIKE $1"
    sql += f" ORDER BY created_at DESC LIMIT {limit} OFFSET {offset}"
    rows = await app.state.db.fetch(sql, *args)
    return [dict(r) for r in rows]


@app.get("/api/transcripts/{tid}", response_model=Transcript)
async def get_transcript(tid: int):
    row = await app.state.db.fetchrow(f"SELECT {COLUMNS} FROM transcripts WHERE id = $1", tid)
    if not row:
        raise HTTPException(404, "Transcript not found")
    return dict(row)


@app.get("/api/usage")
async def get_usage(request: Request):
    return await usage_of(client_id(request))


@app.get("/api/config")
async def get_config():
    """Which engines this server runs, so the page can say so (and grey out what's missing)."""
    engine = stt.engine_name()
    llms = converse.llm_options()
    return {"stt": engine, "tts": "Piper (open source, on this server)" if tts.available() else None,
            "llms": llms, "conversation": bool(engine and llms and (tts.available() or os.getenv("STT_ENGINE") == "echo")),
            "tts_rate": converse.RATE, "turn_end_ms": stt.WhisperStream.END_SILENCE_MS,
            "daily_seconds": DAILY_SECONDS, "max_recording_seconds": MAX_RECORDING_SECONDS}


@app.post("/api/transcripts", response_model=Transcript, status_code=201)
async def create_transcript(body: TranscriptIn, who: str = Depends(write_limit)):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Text is empty")
    async with app.state.db.acquire() as con, con.transaction():
        # Count the save and store it in one transaction; the row lock on usage makes parallel saves queue up.
        used = await con.fetchrow(
            """INSERT INTO usage (day, client, saves) VALUES ($1, $2, 1)
               ON CONFLICT (day, client) DO UPDATE SET saves = usage.saves + 1 RETURNING saves""", today(), who)
        if used["saves"] > DAILY_SAVES:
            raise HTTPException(429, f"Daily limit reached: {DAILY_SAVES} saves a day. It resets at midnight UTC.",
                                headers={"Retry-After": str(seconds_to_reset())})
        row = await con.fetchrow(
            f"""INSERT INTO transcripts (kind, title, text, language, duration_ms) VALUES ($1, $2, $3, $4, $5)
                RETURNING {COLUMNS}""",
            body.kind, (body.title or "").strip() or default_title(text), text, body.language, body.duration_ms,
        )
    return dict(row)


@app.put("/api/transcripts/{tid}", response_model=Transcript)
async def update_transcript(tid: int, body: TranscriptUpdate, _: str = Depends(write_limit)):
    row = await app.state.db.fetchrow(
        f"""UPDATE transcripts SET title = COALESCE($2, title), text = COALESCE($3, text), updated_at = now()
            WHERE id = $1 RETURNING {COLUMNS}""",
        tid, body.title.strip() if body.title else None, body.text.strip() if body.text else None,
    )
    if not row:
        raise HTTPException(404, "Transcript not found")
    return dict(row)


@app.delete("/api/transcripts/{tid}", status_code=204)
async def delete_transcript(tid: int, _: str = Depends(write_limit)):
    result = await app.state.db.execute("DELETE FROM transcripts WHERE id = $1", tid)
    if result.endswith(" 0"):
        raise HTTPException(404, "Transcript not found")


_tts_lock = asyncio.Lock()   # one synthesis at a time keeps the CPU free for everything else
TTS_MAX_CHARS = 2000


@app.get("/api/transcripts/{tid}/speech")
async def speak_transcript(tid: int, _: str = Depends(write_limit)):
    """The transcript read aloud (WAV), synthesised on this server by Piper."""
    if not tts.available():
        raise HTTPException(503, "Text to speech is not installed on this server")
    text = await app.state.db.fetchval("SELECT text FROM transcripts WHERE id = $1", tid)
    if text is None:
        raise HTTPException(404, "Transcript not found")
    async with _tts_lock:
        wav = await asyncio.to_thread(tts.synthesize, text[:TTS_MAX_CHARS])
    return Response(wav, media_type="audio/wav", headers={"Cache-Control": "private, max-age=300"})


@app.websocket("/ws/transcribe")
async def transcribe(ws: WebSocket):
    """Live transcription. Client -> server: binary frames of 16 kHz mono 16-bit PCM, then the text "stop".
    Server -> client JSON: {"type": "ready"}, {"type": "partial"} (grey text) and {"type": "transcript", "text", "final",
    "language"} as words arrive, {"type": "vad"}, {"type": "metrics"} per utterance, {"type": "limit"} when the visitor's
    minutes run out, {"type": "error", "message"}, and {"type": "done", "seconds"}.
    Minutes are charged for the audio the server actually received."""
    await run_session(ws, stt.make_engine)


@app.websocket("/ws/converse")
async def converse_ws(ws: WebSocket, llm: str | None = None):
    """Spoken conversation. The same audio in as /ws/transcribe; out, besides those events: {"type": "user"},
    {"type": "bot"} pieces of the reply, binary frames of its voice (16-bit mono PCM at tts_rate from /api/config),
    {"type": "interrupted"} (stop playing), {"type": "bot_done"} and {"type": "metrics"} per turn."""
    await run_session(ws, lambda: converse.make_conversation(llm))


async def run_session(ws: WebSocket, make_engine):
    await ws.accept()
    who = client_id(ws)

    async def fail(message: str, code: int = 1011):
        await ws.send_json({"type": "error", "message": message})
        await ws.close(code)

    remaining = (await usage_of(who))["remaining_seconds"]
    if remaining <= 0:
        return await fail(f"Daily limit reached: {DAILY_SECONDS // 60} minutes a day. It resets at midnight UTC.", 4429)
    if who in _sessions:
        return await fail("You already have a recording running in another tab.", 4409)
    if len(_sessions) >= MAX_SESSIONS:
        return await fail("The service is busy right now. Please try again in a minute.", 4503)
    try:
        engine = await make_engine()
    except Exception as e:
        log.exception("engine")
        return await fail(f"The speech service is unavailable: {e}")
    if engine is None:
        return await fail("This mode is not configured on this server.")

    budget = min(remaining, MAX_RECORDING_SECONDS) * stt.BYTES_PER_SECOND
    received = 0
    charged = False
    _sessions.add(who)
    try:
        async with engine:
            await ws.send_json({"type": "ready"})
            last_event = asyncio.get_running_loop().time()

            async def forward():
                nonlocal last_event
                async for ev in engine.events():
                    last_event = asyncio.get_running_loop().time()
                    if ev["type"] == "audio":
                        await ws.send_bytes(ev["pcm"])
                    else:
                        await ws.send_json({k: v for k, v in ev.items() if not k.startswith("_")})

            out = asyncio.create_task(forward())
            try:
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        raise WebSocketDisconnect()
                    if msg.get("bytes"):
                        chunk = msg["bytes"][: max(0, budget - received)]
                        received += len(chunk)
                        if chunk:
                            await engine.send(chunk)
                        if received >= budget:
                            await ws.send_json({"type": "limit"})
                            break
                    elif msg.get("text") == "stop":
                        break
                    if out.done():  # the engine stopped on its own (error or closed session)
                        out.result()
                        break
                await engine.end()
                if getattr(engine, "ends_after_end", False):
                    # The engine finishes once the audio it already has is transcribed.
                    await asyncio.wait({out}, timeout=TAIL_SECONDS)
                else:
                    # Let the last words arrive: wait until the engine has been quiet for a second.
                    loop = asyncio.get_running_loop()
                    stop_at, last_event = loop.time(), max(last_event, loop.time())
                    while not out.done() and loop.time() - stop_at < TAIL_SECONDS and loop.time() - last_event < 1.0:
                        await asyncio.sleep(0.1)
            finally:
                out.cancel()
        charged, seconds = True, received
        await spend_seconds(who, math.ceil(seconds / stt.BYTES_PER_SECOND))   # before "done", so the page sees it
        await ws.send_json({"type": "done", "seconds": round(seconds / stt.BYTES_PER_SECOND, 1)})
        await ws.close()
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.exception("session")
        try:
            await fail(f"The speech service failed: {e}")
        except Exception:
            pass
    finally:
        _sessions.discard(who)
        if received and not charged:
            await spend_seconds(who, math.ceil(received / stt.BYTES_PER_SECOND))


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
