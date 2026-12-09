# Bolo: real-time Hindi + English speech to text

Speak in Hindi, English or a mix of both (Hinglish), and the words appear on screen as you talk.
Each recording is saved to PostgreSQL. A history dashboard lets you search, edit and delete transcripts,
and **Listen** reads one aloud with an open-source voice running on the server.

**Live demo:** https://ops.aeon-labs.site/stt/ (allow the microphone)

![Bolo](docs/screenshot.png)

## Features

- **Real-time transcription on the server:** the browser streams microphone audio over a WebSocket to our FastAPI
  service. The service streams it into a **Gemini Live** session (the free API the brief suggests) and sends the
  words back as they are recognised. Gemini detects the language itself, so Hindi, English and mixed sentences
  work without choosing a language first.
- **Open-source text to speech, self-hosted:** [Piper](https://github.com/rhasspy/piper) voices run on the server's
  CPU (about 0.15 s per second of audio). Mixed transcripts are split by script: Devanagari is read by a Hindi
  voice and Latin script by an English voice, and the pieces are joined into one WAV.
- **History with CRUD:** list, search, edit (title and text), delete with undo, copy, listen.
- **Credits and rate limits** for the public demo (below).
- **Tests** against a real Postgres, covering the WebSocket stream, credits and TTS.
  **One command to run:** `docker compose up`.

## Architecture

```
Browser                                        Server (FastAPI)                              External
┌──────────────────────────────┐  WebSocket   ┌─────────────────────────────────┐  stream   ┌──────────────┐
│ mic → AudioWorklet           │ ───PCM────▶  │ /ws/transcribe                  │ ────────▶ │ Gemini Live  │
│ 16 kHz 16-bit, 100 ms frames │ ◀──words───  │   credits · 1 session/visitor   │ ◀──────── │ (transcribe) │
│                              │              │                                 │           └──────────────┘
│ live text, history, editor   │  REST/JSON   │ /api/transcripts  CRUD          │ ──▶ PostgreSQL
│                              │ ──────────▶  │ /api/usage        credits       │     transcripts, usage
│ ▶ Listen                     │ ◀──WAV─────  │ /api/…/speech     Piper TTS     │
└──────────────────────────────┘              └─────────────────────────────────┘
```

| File | What it does |
| --- | --- |
| `app/main.py` | FastAPI app: schema, CRUD, the transcription WebSocket, credits, read-aloud |
| `app/stt.py` | Speech engines behind one interface (`send`, `end`, `events`): `GeminiLive`, and `Echo` for tests |
| `app/tts.py` | Piper text to speech with per-script voices |
| `app/static/capture-worklet.js` | Microphone → 16 kHz PCM frames (resampled if the browser runs at another rate) |
| `app/static/app.js` | Streaming client, live text, history dashboard |

### Choosing the speech engine

The brief asks for a self-deployed service and suggests the Gemini Live free API. Before choosing, I tried a fully
self-hosted open model on the deployment server: Whisper large-v3-turbo (int8, faster-whisper). It transcribes
Hinglish well, but on a shared CPU without a GPU it takes 6–14 s per 3–4 s phrase. That is far from real time, and
smaller Whisper models garble mixed Hindi and English. So the service runs on our server and owns the audio stream,
sessions and credits, while recognition is done by Gemini Live.

The engine is one small class. With a GPU, a self-hosted model (Whisper or AI4Bharat's IndicConformer) would slot in
behind the same `send` / `end` / `events` interface without touching the API, the database or the page.

## Run locally

```bash
cp .env.example .env    # then put a free key from https://aistudio.google.com/apikey in GEMINI_API_KEY
docker compose up --build
# open http://localhost:8000
```

`localhost` counts as a secure origin, so the microphone works without HTTPS locally. Without a key, set
`STT_ENGINE=echo` to try the whole flow with a stand-in engine that writes one word per second of audio.

Without Docker (needs Postgres):

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
mkdir voices   # download hi_IN-priyamvada-medium and en_US-hfc_female-medium (.onnx + .onnx.json) from rhasspy/piper-voices
DATABASE_URL=postgresql://user:pass@localhost:5432/stt GEMINI_API_KEY=... .venv/bin/uvicorn app.main:app --reload
```

## API

| Method | Path | Body / query | Result |
| --- | --- | --- | --- |
| `WS` | `/ws/transcribe` | binary 16 kHz mono PCM frames, then the text `stop` | JSON events: `ready`, `transcript {text, final, language}`, `limit`, `error`, `done {seconds}` |
| `GET` | `/api/transcripts` | `q` (search title and text), `limit`, `offset` | newest first |
| `GET` | `/api/transcripts/{id}` | | one transcript |
| `POST` | `/api/transcripts` | `{text, title?, language?, duration_ms?}` | `201`, title defaults to the first 8 words |
| `PUT` | `/api/transcripts/{id}` | `{title?, text?}` | updated transcript |
| `DELETE` | `/api/transcripts/{id}` | | `204` |
| `GET` | `/api/transcripts/{id}/speech` | | `audio/wav`, read by Piper |
| `GET` | `/api/usage` | | today's credits: used, remaining, saves, seconds until reset |
| `GET` | `/api/config` | | which speech and voice engines are running |
| `GET` | `/api/health` | | checks the database |

Interactive docs: `/docs`.

## Credits and rate limits

The demo is public and the speech API has quotas, so the server meters use:

| Limit | Default | Setting |
| --- | --- | --- |
| Audio streamed per visitor per day | 10 min | `DAILY_SECONDS=600` |
| Transcripts saved per visitor per day | 30 | `DAILY_SAVES=30` |
| Create / edit / delete / listen requests per visitor per minute | 20 | `WRITES_PER_MINUTE=20` |
| Length of one recording | 5 min | `MAX_RECORDING_SECONDS=300` |
| Live recordings at once (all visitors) / per visitor | 5 / 1 | `MAX_SESSIONS=5` |

- **Who is a visitor:** a SHA-256 of a secret salt, the date and the client IP (from nginx's `X-Real-IP`). No IP
  is stored, and the hash changes every day.
- **Minutes are measured by the server:** it counts the audio bytes it actually received, so a client can't
  under-report. A recording that reaches the budget is stopped with a `limit` event, and its text up to then is
  kept.
- **Credits** live in a `usage` table keyed by day and visitor. Saves are counted in the same transaction as the
  insert, and the row lock keeps parallel saves from overspending. Deletes don't refund anything.
- **Over a limit,** REST calls get `429` with `Retry-After`, and the WebSocket closes with code `4429`.
- **The page** shows the minutes left and disables the mic until midnight UTC.
- **The per-minute window** is kept in memory, which is enough for one app process. Several processes would need
  it in Redis or Postgres.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
DATABASE_URL=postgresql://stt:stt@localhost:5432/stt_test .venv/bin/pytest -q
```

These run with the `Echo` engine. They cover:

- the CRUD round trip, search, ordering, titles and validation;
- live streaming over the WebSocket and server-measured charging;
- the recording cut-off at the daily budget, and the refusal once it's spent;
- one recording per visitor, the save count, separate visitors and the per-minute limit;
- the read-aloud WAV (when the Piper voices are present).
