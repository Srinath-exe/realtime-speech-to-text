# Bolo: real-time Hindi + English speech to text, and a voice assistant that talks back

Speak in Hindi, English or a mix of both (Hinglish). Bolo has two modes:

- **Transcribe:** the words appear as you talk.
- **Conversation (full duplex):** Bolo hears you, answers out loud in the language you spoke, and stops talking the
  moment you cut in.

Every session is saved to PostgreSQL. Under each reply you see how long it took, and "How it works" flips the chat
latency is broken down by stage, and the saved transcripts can be searched, edited, deleted and read aloud.
Every model is open source.

**Live demo:** https://ops.aeon-labs.site/stt/ (allow the microphone)

![Bolo](docs/screenshot.png)

## Features

- **Conversation mode, full duplex:** your speech is transcribed by Whisper, answered by an open-weight LLM
  (**gpt-oss-120b** or **Qwen 3.8 27B**, served by Cerebras and streamed token by token), and spoken by Piper one
  sentence at a time, so the first sentence plays while the rest is still being written. The microphone stays open
  while Bolo talks: as soon as you speak, the reply is cancelled on the server and its audio stops in the browser.
  If speaker echo gets past the browser's echo cancellation, words that match Bolo's own reply are ignored, so it
  never answers itself.
- **A technical console:** a live timeline of every event (voice activity, partial text, your turn, the reply as
  it's written, barge-ins, the GPU waking), and a latency table per turn: end of turn, STT (with the GPU's own
  time), LLM first token, TTS first audio and the total.
- **Real-time transcription with an open-source model we deploy ourselves:** the browser streams microphone audio
  over a WebSocket to our FastAPI service. The service detects when you speak and sends each phrase to **Whisper
  large-v3-turbo**, which we host on a GPU that sleeps when nobody is talking (`modal/whisper_service.py`). Grey live
  text appears about a second behind your voice and turns black when you pause. Hindi is written in Devanagari and
  English in Latin script, with no language to pick. **Gemini Live** (the free API the brief mentions) is built in
  as a second engine.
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
│ mic → AudioWorklet           │ ───PCM────▶  │ /ws/transcribe, /ws/converse    │ utterance │ Whisper      │
│ 16 kHz 16-bit, 100 ms frames │ ◀──events──  │   voice activity → utterances   │ ────────▶ │ large-v3-    │
│                              │              │   credits · 1 session/visitor   │ ◀──text── │ turbo, L4 GPU│
│ reply audio → AudioContext   │ ◀──PCM─────  │   conversation: reply + barge-in│           └──────────────┘
│ (stopped on "interrupted")   │              │   Piper, sentence by sentence   │ ──▶ Cerebras: gpt-oss-120b
│                              │              │                                 │     / Qwen (streamed)
│ timeline, latency, history   │  REST/JSON   │ /api/transcripts  CRUD          │ ──▶ PostgreSQL
│                              │ ──────────▶  │ /api/usage        credits       │     transcripts, usage
│ ▶ Listen                     │ ◀──WAV─────  │ /api/…/speech     Piper TTS     │
└──────────────────────────────┘              └─────────────────────────────────┘
```

| File | What it does |
| --- | --- |
| `app/main.py` | FastAPI app: schema, CRUD, the transcription WebSocket, credits, read-aloud |
| `app/converse.py` | Conversation mode: Whisper → LLM (streamed) → Piper per sentence, barge-in, echo guard, per-turn timings |
| `app/stt.py` | Speech engines behind one interface (`send`, `end`, `events`): `WhisperStream` (voice activity detection, live partials), `GeminiLive`, and `Echo` for tests |
| `modal/whisper_service.py` | The GPU service: Whisper large-v3-turbo (faster-whisper, float16) on one L4 that scales to zero, token-protected |
| `app/tts.py` | Piper text to speech with per-script voices |
| `app/static/capture-worklet.js` | Microphone → 16 kHz PCM frames (resampled if the browser runs at another rate) |
| `app/static/app.js` | The console: streaming client, timeline, latency table, reply playback, history |

### Choosing the speech engine

**Live now: Whisper base.en (English) on the app server's CPU, about 1 s per phrase.** Earlier it ran Whisper small (faster-whisper, int8), loaded once
inside the FastAPI process and baked into the Docker image, so there is no GPU and no outside speech service. Measured
on this server (8-core AMD EPYC, 6 threads):

| Model | Hindi phrase (6 s) | English phrase (3.6 s) | Result |
| --- | --- | --- | --- |
| Whisper base | 1.7 s | 1.1 s | writes Hindi in Urdu script, so it can't be used |
| **Whisper small** | **3.4 s** | **2.7 s** | correct Devanagari Hindi and English |
| Whisper large-v3-turbo | 11 s | 15 s | most accurate, too slow on a CPU |

Phrases appear a moment after each pause, with no partial text: on a CPU every partial would delay the final words.
Set `WHISPER_LOCAL_MODEL` to empty and `WHISPER_URL` to use the GPU service below instead (faster and more accurate).

The GPU option, kept in the repo:

The brief asks for a self-deployed open-source service. Whisper large-v3-turbo handles Hindi, English and code-mixed
speech well. On the app server's CPU, though, it needs 6–14 s for a 3–4 s phrase, which is far from real time. So it
runs as its own small GPU service:

- **Speed:** about 0.3 s of GPU time per phrase, and about 0.85 s per request end to end.
- **Cost:** one L4, which scales to zero after 5 idle minutes and is capped at one container. GPU time is paid only
  while someone is talking.
- **Cold start:** about 8 s. The page says "Waking the open-source speech model…", and the audio spoken meanwhile is
  kept and transcribed once the GPU is up.

Whisper decides one language per window. It translated a Hindi sentence into English when an English prompt pushed it
that way, so each utterance is transcribed on its own, without a prompt. Utterances end after a 0.5 s pause, so a
change of language usually starts a new one.

Gemini Live is the second engine behind the same `send` / `end` / `events` interface. It is used when no Whisper
service is configured.

### Measured latency (conversation)

From the live console, with the GPU warm (you stop talking → first audio of Bolo's reply):

| end of turn | STT (GPU) | LLM 1st token | TTS 1st audio | total |
| --- | --- | --- | --- | --- |
| 500 ms | 890 ms (319 ms) | 454 ms | 180 ms | **2.1 s** |

- **End of turn** is the 0.5 s pause that tells the server you've finished.
- **STT** is mostly the network round trip to the GPU, which is in the US.
- **TTS** only times the first sentence; the rest is synthesised while it plays.

## Run locally

```bash
modal secret create bolo-whisper WHISPER_TOKEN=<random>   # once
modal deploy modal/whisper_service.py                     # prints the transcribe URL
cp .env.example .env    # WHISPER_URL + WHISPER_TOKEN, and CEREBRAS_API_KEY for conversation mode
docker compose up --build
# open http://localhost:8000
```

`localhost` counts as a secure origin, so the microphone works without HTTPS locally. Without either engine, set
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
| `WS` | `/ws/transcribe` | binary 16 kHz mono PCM frames, then the text `stop` | JSON events: `ready`, `partial`, `transcript {text, final, language}`, `vad`, `metrics`, `limit`, `error`, `done {seconds}` |
| `WS` | `/ws/converse?llm=` | the same | the same, plus `user`, `bot` (pieces of the reply), binary PCM frames of its voice, `interrupted`, `bot_done`, `metrics {turn, eou_ms, stt_ms, llm_ms, tts_ms, total_ms}` |
| `GET` | `/api/transcripts` | `q` (search title and text), `limit`, `offset` | newest first |
| `GET` | `/api/transcripts/{id}` | | one transcript |
| `POST` | `/api/transcripts` | `{text, kind?, title?, language?, duration_ms?}` | `201`. `kind` is `transcript` or `conversation` (one `You:` / `Bolo:` line per turn); the title defaults to the first 8 words |
| `PUT` | `/api/transcripts/{id}` | `{title?, text?}` | updated transcript |
| `DELETE` | `/api/transcripts/{id}` | | `204` |
| `GET` | `/api/transcripts/{id}/speech` | | `audio/wav`, read by Piper |
| `GET` | `/api/usage` | | today's credits: used, remaining, saves, seconds until reset |
| `GET` | `/api/config` | | which engines and LLMs are running, the reply audio's sample rate |
| `GET` | `/api/health` | | checks the database |

Interactive docs: `/docs`.

## Credits and rate limits

The demo is public and every minute of speech costs GPU time, so the server meters use:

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

These run with the `Echo` engine, and with a fake GPU service for Whisper's voice-activity logic. They cover:

- the CRUD round trip, search, ordering, titles and validation;
- live streaming over the WebSocket and server-measured charging;
- the recording cut-off at the daily budget, and the refusal once it's spent;
- one recording per visitor, the save count, separate visitors and the per-minute limit;
- the read-aloud WAV (when the Piper voices are present);
- how the Whisper engine cuts phrases and sends live partials;
- a whole conversation over `/ws/converse` (your turn, the streamed reply, its audio, the timings);
- barge-in: talking over a reply cancels it; and the echo guard and sentence splitting.
