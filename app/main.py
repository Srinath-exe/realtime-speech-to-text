"""Speech to Text: FastAPI backend.

Serves the single-page frontend (app/static) and a small REST API over a Postgres table of transcripts.
Speech recognition itself runs live in the browser (Web Speech API), so the server only stores and manages text.

Fair use: each visitor (a salted hash of the IP that changes every day, so no address is stored) gets a daily budget of
recorded minutes and saves, plus a per-minute cap on writes. See "Credits and rate limits" below.
"""
import hashlib
import os
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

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
CREATE INDEX IF NOT EXISTS transcripts_created_idx ON transcripts (created_at DESC);
CREATE TABLE IF NOT EXISTS usage (
    day     DATE    NOT NULL,
    client  TEXT    NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    saves   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, client)
);
"""

COLUMNS = "id, title, text, language, duration_ms, created_at, updated_at"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with app.state.db.acquire() as con:
        await con.execute(SCHEMA)
    yield
    await app.state.db.close()


# ---------- credits and rate limits ----------
DAILY_SECONDS = int(os.getenv("DAILY_SECONDS", 600))         # recorded audio a visitor can save per day (10 min)
DAILY_SAVES = int(os.getenv("DAILY_SAVES", 30))              # transcripts a visitor can save per day
WRITES_PER_MINUTE = int(os.getenv("WRITES_PER_MINUTE", 20))  # create / edit / delete requests per minute
GRACE_SECONDS = 60          # a recording that starts with credit left may run this far past the budget
SECONDS_PER_WORD = 0.4      # people speak ~2.5 words a second: the floor charged when a client reports a short duration
SALT = os.getenv("RATE_SALT") or secrets.token_hex(16)
_writes: dict[str, deque] = defaultdict(deque)


def today() -> date:
    return datetime.now(timezone.utc).date()


def seconds_to_reset() -> int:
    now = datetime.now(timezone.utc)
    return int((datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), timezone.utc) - now).total_seconds()) + 1


def client_id(request: Request) -> str:
    """Who is asking: nginx sets X-Real-IP to the connecting address (it can't be spoofed through the proxy)."""
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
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


def charge(text: str, duration_ms: int) -> int:
    return max(round(duration_ms / 1000), round(len(text.split()) * SECONDS_PER_WORD), 1)


async def usage_of(who: str) -> dict:
    row = await app.state.db.fetchrow("SELECT seconds, saves FROM usage WHERE day = $1 AND client = $2", today(), who)
    used, saves = (row["seconds"], row["saves"]) if row else (0, 0)
    return {"used_seconds": used, "limit_seconds": DAILY_SECONDS, "remaining_seconds": max(0, DAILY_SECONDS - used),
            "saves": saves, "limit_saves": DAILY_SAVES, "resets_in_seconds": seconds_to_reset()}


# ROOT_PATH: the path prefix when served behind a proxy (e.g. /stt), so the /docs page finds its OpenAPI schema.
app = FastAPI(title="Speech to Text", lifespan=lifespan, root_path=os.getenv("ROOT_PATH", ""))


class TranscriptIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    title: str | None = Field(default=None, max_length=200)
    language: str = Field(default="hi-IN", max_length=20)
    duration_ms: int = Field(default=0, ge=0, le=24 * 3600 * 1000)


class TranscriptUpdate(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=20000)
    title: str | None = Field(default=None, min_length=1, max_length=200)


class Transcript(BaseModel):
    id: int
    title: str
    text: str
    language: str
    duration_ms: int
    created_at: datetime
    updated_at: datetime


def default_title(text: str) -> str:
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


@app.post("/api/transcripts", response_model=Transcript, status_code=201)
async def create_transcript(body: TranscriptIn, who: str = Depends(write_limit)):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Text is empty")
    cost = charge(text, body.duration_ms)
    async with app.state.db.acquire() as con, con.transaction():
        # Spend the credits and save in one transaction; the row lock on usage makes parallel saves queue up.
        used = await con.fetchrow(
            """INSERT INTO usage (day, client) VALUES ($1, $2) ON CONFLICT (day, client) DO UPDATE SET day = EXCLUDED.day
               RETURNING seconds, saves""", today(), who)
        reset = {"Retry-After": str(seconds_to_reset())}
        if used["saves"] >= DAILY_SAVES:
            raise HTTPException(429, f"Daily limit reached: {DAILY_SAVES} saves a day. It resets at midnight UTC.", headers=reset)
        if used["seconds"] >= DAILY_SECONDS or used["seconds"] + cost > DAILY_SECONDS + GRACE_SECONDS:
            raise HTTPException(429, f"Daily limit reached: {DAILY_SECONDS // 60} minutes of recording a day. "
                                     "It resets at midnight UTC.", headers=reset)
        await con.execute("UPDATE usage SET seconds = LEAST($3, seconds + $4), saves = saves + 1 WHERE day = $1 AND client = $2",
                          today(), who, DAILY_SECONDS, cost)
        row = await con.fetchrow(
            f"INSERT INTO transcripts (title, text, language, duration_ms) VALUES ($1, $2, $3, $4) RETURNING {COLUMNS}",
            (body.title or "").strip() or default_title(text), text, body.language, body.duration_ms,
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


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
