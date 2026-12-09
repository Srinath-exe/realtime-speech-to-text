# Bolo: real-time Hindi + English speech to text

Speak in Hindi, English or a mix of both (Hinglish) and the words appear on screen as you talk.
Each recording is saved to PostgreSQL, and a history dashboard lets you search, read aloud, edit and delete transcripts.

**Live demo:** https://ops.aeon-labs.site/stt/ (use Chrome or Edge and allow the microphone)

![Speech to Text](docs/screenshot.png)

## Features

- **Live transcription:** interim words appear in grey while you speak and turn black once recognised.
  It listens continuously until you press stop.
- **Multilingual:** Hindi + English mixed in one sentence (`hi-IN`),
  Indian and US English, Marathi, Kannada, Tamil and Telugu.
- **History with CRUD:** every recording is stored with its language and duration. You can list, search,
  open/edit (title and text), delete and copy, and **Play** reads a transcript aloud (text to speech).
- **Daily credits and rate limits:** each visitor gets 10 minutes of recording and 30 saves a day, and 20 changes
  a minute. The page shows the minutes left and stops recording when they run out.
- **REST API** with validation, plus API tests against a real Postgres.
- **One command to run:** `docker compose up` starts the app and the database.

## Architecture

```
Browser                                         Server (FastAPI)                 PostgreSQL
┌──────────────────────────────┐   REST/JSON   ┌───────────────────────────┐    ┌──────────────┐
│ mic → Web Speech API (live)  │ ────────────▶ │ /api/transcripts  (CRUD)  │ ─▶ │ transcripts  │
│ interim + final text         │ ◀──────────── │ asyncpg connection pool   │    └──────────────┘
│ history dashboard, edit, TTS │               │ serves the static page    │
└──────────────────────────────┘               └───────────────────────────┘
```

| Layer | Choice |
| --- | --- |
| Speech to text | Browser Web Speech API, `continuous` + `interimResults`, restarted automatically when the browser ends a session |
| Text to speech | Browser `speechSynthesis`, using a voice for the transcript's language |
| Backend | Python 3.12, FastAPI, Pydantic, asyncpg |
| Database | PostgreSQL 16 (table created on start-up) |
| Frontend | Plain HTML, CSS and JavaScript, no build step |
| Deploy | Docker Compose behind nginx (HTTPS, which the microphone needs) |

### Why the browser recogniser

I first tried a self-hosted open-source model: Whisper large-v3-turbo (int8, faster-whisper) on the deployment
server. It transcribes Hinglish well, writing mixed speech as readable romanised Hindi, but on a CPU-only server it
takes 6–14 s per 3–4 s phrase. That is too slow to show words while someone is talking, and smaller Whisper models
garble mixed Hindi and English. Without a GPU, the browser's recogniser is the option that is truly real-time, costs
nothing and keeps the server light. The server only stores text, so another engine can be swapped in later without
touching the API or the database. Two options: Whisper on a GPU streaming over a WebSocket, or a streaming cloud API
such as Gemini Live or Amazon Transcribe.

## Credits and rate limits

The demo is public, so the API protects itself from spam and runaway scripts:

| Limit | Default | Setting |
| --- | --- | --- |
| Recorded time saved per visitor per day | 10 min | `DAILY_SECONDS=600` |
| Transcripts saved per visitor per day | 30 | `DAILY_SAVES=30` |
| Create / edit / delete requests per visitor per minute | 20 | `WRITES_PER_MINUTE=20` |

- **Who is a visitor:** a SHA-256 of a secret salt, the date and the client IP (from nginx's `X-Real-IP`). No IP
  is stored, and the hash changes every day.
- **What a save costs:** the reported recording length, but at least 0.4 s per word. That way a client can't save
  long text for free by reporting zero seconds.
- **Daily credits** live in a `usage` table keyed by day and visitor. They are spent in the same transaction as
  the insert, and the row lock keeps parallel saves from overspending. A recording that starts with credit left
  may run up to 60 s past the budget, so nobody loses the end of a sentence.
- **Over a limit,** the API returns `429` with a `Retry-After` header.
- **Deletes don't refund credits.**
- **The per-minute window** is kept in memory, which is enough for a single app process. Several processes would
  need it in Redis or Postgres.
- **What the page does:** it reads `GET /api/usage`, shows the minutes left, stops recording when they run out
  and disables the mic until midnight UTC.

## Run locally

```bash
docker compose up --build
# open http://localhost:8000
```

Without Docker (needs a Postgres database):

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
DATABASE_URL=postgresql://user:pass@localhost:5432/stt .venv/bin/uvicorn app.main:app --reload
```

`localhost` counts as a secure origin, so the microphone works without HTTPS locally.

## API

| Method | Path | Body / query | Result |
| --- | --- | --- | --- |
| `GET` | `/api/transcripts` | `q` (search title and text), `limit`, `offset` | newest first |
| `GET` | `/api/transcripts/{id}` | | one transcript |
| `POST` | `/api/transcripts` | `{text, title?, language?, duration_ms?}` | `201`, title defaults to the first 8 words |
| `PUT` | `/api/transcripts/{id}` | `{title?, text?}` | updated transcript |
| `DELETE` | `/api/transcripts/{id}` | | `204` |
| `GET` | `/api/usage` | | today's credits: used, remaining, saves, seconds until reset |
| `GET` | `/api/health` | | checks the database |

Interactive docs: `/docs`.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
DATABASE_URL=postgresql://stt:stt@localhost:5432/stt_test .venv/bin/pytest -q
```

They cover the create → read → update → delete round trip, search, ordering, default titles, validation, the daily
recording and save budgets, per-visitor separation and the per-minute limit,
against a real Postgres (the test database is emptied).

## Project layout

```
app/main.py          FastAPI app: schema, models, CRUD routes, static files
app/static/          index.html, app.js (recognition + dashboard), style.css
tests/test_api.py    API tests
Dockerfile, docker-compose.yml
```
