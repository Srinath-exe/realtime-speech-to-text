"""Speech to Text: FastAPI backend.

Serves the single-page frontend (app/static) and a small REST API over a Postgres table of transcripts.
Speech recognition itself runs live in the browser (Web Speech API), so the server only stores and manages text.
"""
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import asyncpg
from fastapi import FastAPI, HTTPException, Query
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
"""

COLUMNS = "id, title, text, language, duration_ms, created_at, updated_at"


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with app.state.db.acquire() as con:
        await con.execute(SCHEMA)
    yield
    await app.state.db.close()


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


@app.post("/api/transcripts", response_model=Transcript, status_code=201)
async def create_transcript(body: TranscriptIn):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Text is empty")
    row = await app.state.db.fetchrow(
        f"INSERT INTO transcripts (title, text, language, duration_ms) VALUES ($1, $2, $3, $4) RETURNING {COLUMNS}",
        (body.title or "").strip() or default_title(text), text, body.language, body.duration_ms,
    )
    return dict(row)


@app.put("/api/transcripts/{tid}", response_model=Transcript)
async def update_transcript(tid: int, body: TranscriptUpdate):
    row = await app.state.db.fetchrow(
        f"""UPDATE transcripts SET title = COALESCE($2, title), text = COALESCE($3, text), updated_at = now()
            WHERE id = $1 RETURNING {COLUMNS}""",
        tid, body.title.strip() if body.title else None, body.text.strip() if body.text else None,
    )
    if not row:
        raise HTTPException(404, "Transcript not found")
    return dict(row)


@app.delete("/api/transcripts/{tid}", status_code=204)
async def delete_transcript(tid: int):
    result = await app.state.db.execute("DELETE FROM transcripts WHERE id = $1", tid)
    if result.endswith(" 0"):
        raise HTTPException(404, "Transcript not found")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
