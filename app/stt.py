"""Real-time speech to text engines.

The browser streams 16 kHz mono 16-bit PCM to our WebSocket; an engine turns it into text as it arrives.

  WhisperStream  Open-source Whisper large-v3-turbo on our own GPU service (modal/whisper_service.py, scales to zero).
              A simple voice-activity detector cuts the stream into utterances; the growing utterance is sent about once
              a second for live partial text, and the whole utterance once more when the speaker pauses (final text).
  GeminiLive  Google's Gemini Live API (the assignment's suggested free service). Audio is streamed into a Live
              session with input transcription on; we forward its transcription of what the user said, which
              handles Hindi, English and code-mixed speech without being told the language. The model's own
              replies are ignored.
  Echo        A stand-in for tests and local development without a key: one word per second of audio.

An engine is an async context manager with send(pcm), end() and events(). events() yields
  {"type": "transcript", "text": <text to append>, "final": bool, "language": str | None}
  {"type": "partial", "text": <the utterance so far, replaces the previous partial>}
  {"type": "status", "message": <shown to the user; "" clears it>}
  {"type": "vad", "speaking": bool}            (WhisperStream) the speaker started / stopped talking
  {"type": "metrics", "eou_ms", "stt_ms", "gpu_ms", "total_ms", "audio_ms"}   (WhisperStream) after each final:
      end of turn (the pause that closed the utterance), the request to the GPU service, the model's own time on the
      GPU, and total = from the last voiced frame to the text being ready.
Keys starting with "_" are internal (the server strips them before sending). Engines with ends_after_end = True
finish events() once everything sent before end() is transcribed.
"""
import asyncio
import logging
import os
import time
from collections import deque
from typing import AsyncIterator

import numpy as np

log = logging.getLogger("stt")

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2

SILENT_INSTRUCTION = (
    "You are a transcription service. Never answer, never speak, never comment. "
    "The user's speech is transcribed separately; you produce nothing."
)


class Echo:
    """Emits one placeholder word per second of audio received (no network, deterministic)."""

    ends_after_end = True

    def __init__(self, finals: bool = False):
        self._q: asyncio.Queue = asyncio.Queue()
        self._bytes = 0
        self._finals = finals   # one final utterance per second (for the conversation tests) instead of running text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, pcm: bytes):
        before = self._bytes // BYTES_PER_SECOND
        self._bytes += len(pcm)
        for _ in range(self._bytes // BYTES_PER_SECOND - before):
            await self._q.put({"type": "transcript", "text": "shabd ", "final": self._finals, "language": "hi-IN",
                               "_t_end": time.monotonic()})

    async def end(self):
        await self._q.put({"type": "transcript", "text": "", "final": True, "language": "hi-IN"})
        await self._q.put(None)

    async def events(self) -> AsyncIterator[dict]:
        while (ev := await self._q.get()) is not None:
            yield ev


def ms(seconds: float) -> int:
    return int(round(seconds * 1000))


class WhisperStream:
    """Live transcription with open-source Whisper on our GPU service. See the module docstring."""

    ends_after_end = True
    FRAME = 3200               # 100 ms of 16 kHz 16-bit audio
    PREROLL_FRAMES = 3         # keep 300 ms before speech starts, so the first syllable isn't cut
    END_SILENCE_MS = 500       # a pause this long ends an utterance (short, so a switch of language often starts a new one)
    MAX_UTTERANCE_MS = 25000   # Whisper reads 30 s windows
    PARTIAL_EVERY_S = 1.0
    MIN_SPEECH_MS = 250        # shorter blips (a click, a cough) are not sent

    def __init__(self, url: str, token: str, transport=None):
        import httpx

        self._url = url.rstrip("/")
        self._http = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=90, transport=transport)
        self._out: asyncio.Queue = asyncio.Queue()
        self._jobs: asyncio.Queue = asyncio.Queue()
        self._buf = bytearray()                # audio not yet cut into frames
        self._pre: deque = deque(maxlen=self.PREROLL_FRAMES)
        self._utt = bytearray()                # the current utterance
        self._in_speech = False
        self._voiced_ms = self._silent_ms = 0
        self._noise = 200.0                    # running estimate of the room's level (RMS)
        self._last_partial = 0.0
        self._last_voice = 0.0                 # when the last voiced frame arrived (end of speech, for latency)
        self._announced = False                # a "vad speaking" event was sent for this utterance
        self._worker: asyncio.Task | None = None

    async def __aenter__(self):
        self._worker = asyncio.create_task(self._work())
        return self

    async def __aexit__(self, *exc):
        if self._worker and not self._worker.done():
            self._worker.cancel()
        await self._http.aclose()
        return False

    # ----- voice activity -----
    async def send(self, pcm: bytes):
        self._buf += pcm
        while len(self._buf) >= self.FRAME:
            frame, self._buf = bytes(self._buf[: self.FRAME]), self._buf[self.FRAME:]
            await self._frame(frame)

    async def _frame(self, frame: bytes):
        rms = float(np.sqrt(np.mean(np.frombuffer(frame, dtype=np.int16).astype(np.float32) ** 2)))
        speech = rms > max(500.0, self._noise * 3)
        if not speech:
            self._noise = 0.95 * self._noise + 0.05 * rms
        if speech:
            self._last_voice = time.monotonic()
        if not self._in_speech:
            if speech:
                self._in_speech, self._voiced_ms, self._silent_ms = True, 100, 0
                self._utt = bytearray(b"".join(self._pre)) + frame
                self._pre.clear()
            else:
                self._pre.append(frame)
            return
        self._utt += frame
        if speech:
            self._voiced_ms += 100
            self._silent_ms = 0
            if self._voiced_ms >= 300 and not self._announced:   # real speech, not a click: say so (barge-in)
                self._announced = True
                await self._out.put({"type": "vad", "speaking": True})
        else:
            self._silent_ms += 100
        if self._silent_ms >= self.END_SILENCE_MS or len(self._utt) >= self.MAX_UTTERANCE_MS * 32:
            await self._cut()
        elif self.PARTIAL_EVERY_S and time.monotonic() - self._last_partial >= self.PARTIAL_EVERY_S and self._voiced_ms >= 300:
            self._last_partial = time.monotonic()
            await self._jobs.put(("partial", bytes(self._utt), None))

    async def _cut(self):
        if self._in_speech and self._voiced_ms >= self.MIN_SPEECH_MS:
            now = time.monotonic()
            await self._jobs.put(("final", bytes(self._utt), {"t_end": self._last_voice, "t_cut": now}))
        if self._announced:
            await self._out.put({"type": "vad", "speaking": False})
        self._in_speech, self._utt, self._voiced_ms, self._silent_ms = False, bytearray(), 0, 0
        self._announced = False

    async def end(self):
        await self._cut()
        await self._jobs.put(None)

    # ----- requests to the GPU service, one at a time and in order -----
    async def _work(self):
        try:
            await self._wake()
            while (job := await self._jobs.get()) is not None:
                kind, pcm, when = job
                if kind == "partial" and not self._jobs.empty():
                    continue  # a newer partial or the final is already waiting: skip this one
                t0 = time.monotonic()
                text, language, gpu_s = await self._transcribe(pcm)
                if kind == "partial":
                    await self._out.put({"type": "partial", "text": text})
                elif text:
                    done = time.monotonic()
                    timing = {"eou_ms": ms(when["t_cut"] - when["t_end"]), "stt_ms": ms(done - t0), "gpu_ms": ms(gpu_s)}
                    await self._out.put({"type": "partial", "text": ""})
                    await self._out.put({"type": "transcript", "text": text + " ", "final": True, "language": language,
                                         "_t_end": when["t_end"], "_timing": timing})
                    await self._out.put({"type": "metrics", **timing, "total_ms": ms(done - when["t_end"]),
                                         "audio_ms": len(pcm) // 32})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("whisper")
            await self._out.put({"type": "error", "message": f"The speech model failed: {e}"})
        finally:
            await self._out.put(None)

    async def _wake(self):
        t = time.monotonic()
        wake = asyncio.create_task(self._http.get(self._url.replace("-transcribe", "-health")))
        done, _ = await asyncio.wait({wake}, timeout=1.5)
        if not done:  # the GPU was asleep: say so while it starts
            await self._out.put({"type": "status", "message": "Waking the open-source speech model… (about 10 s)"})
        (await wake).raise_for_status()
        if time.monotonic() - t > 1.5:
            await self._out.put({"type": "status", "message": ""})

    async def _transcribe(self, pcm: bytes) -> tuple[str, str | None, float]:
        # No earlier text is sent as a prompt: an English prompt made Whisper translate a following Hindi sentence
        # into English instead of writing it down. Each utterance is detected on its own.
        r = await self._http.post(self._url, content=pcm)
        r.raise_for_status()
        j = r.json()
        return j["text"].strip(), j.get("language"), float(j.get("seconds") or 0)

    async def events(self) -> AsyncIterator[dict]:
        while (ev := await self._out.get()) is not None:
            yield ev


_local_model = None
_local_lock: asyncio.Lock | None = None   # created inside the running loop


def local_model():
    """Whisper small (faster-whisper, int8) loaded once in this process."""
    global _local_model
    if _local_model is None:
        from faster_whisper import WhisperModel

        _local_model = WhisperModel(os.environ["WHISPER_LOCAL_MODEL"], device="cpu", compute_type="int8",
                                    cpu_threads=int(os.getenv("WHISPER_THREADS", 6)))
    return _local_model


class LocalWhisperStream(WhisperStream):
    """The same voice-activity logic as WhisperStream, with Whisper small running on this server's CPU, in-process.
    About 2.5-3.5 s per phrase here, so there are no partials: each phrase appears once its pause is heard."""

    PARTIAL_EVERY_S = 0

    def __init__(self):
        super().__init__("http://local", "")

    async def _wake(self):
        await asyncio.to_thread(local_model)

    async def _transcribe(self, pcm: bytes) -> tuple[str, str | None, float]:
        global _local_lock
        if _local_lock is None:
            _local_lock = asyncio.Lock()
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768

        def run():
            t = time.perf_counter()
            segments, info = local_model().transcribe(audio, beam_size=1, condition_on_previous_text=False,
                                                      without_timestamps=True)
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return text, info.language, time.perf_counter() - t

        async with _local_lock:   # one phrase at a time: the CPU is shared
            return await asyncio.to_thread(run)


class GeminiLive:
    """Streams audio into a Gemini Live session and yields its input transcription."""

    ends_after_end = False

    def __init__(self, api_key: str, model: str):
        from google import genai  # imported here so tests and key-less runs don't need it

        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._cm = None
        self._session = None

    async def __aenter__(self):
        from google.genai import types

        # Native-audio Live models only answer in audio; the others can answer in text. Either way we ignore the
        # answer and only read the transcription of the user's audio.
        modality = types.Modality.AUDIO if "native-audio" in self._model else types.Modality.TEXT
        config = types.LiveConnectConfig(
            response_modalities=[modality],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            system_instruction=SILENT_INSTRUCTION,
        )
        self._cm = self._client.aio.live.connect(model=self._model, config=config)
        self._session = await self._cm.__aenter__()
        return self

    async def __aexit__(self, *exc):
        if self._cm:
            await self._cm.__aexit__(*exc)
        return False

    async def send(self, pcm: bytes):
        from google.genai import types

        await self._session.send_realtime_input(audio=types.Blob(data=pcm, mime_type=f"audio/pcm;rate={SAMPLE_RATE}"))

    async def end(self):
        await self._session.send_realtime_input(audio_stream_end=True)

    async def events(self) -> AsyncIterator[dict]:
        while True:  # receive() ends after each model turn; keep listening until the session closes
            async for msg in self._session.receive():
                sc = msg.server_content
                tr = sc.input_transcription if sc else None
                if tr and (tr.text or tr.finished):
                    yield {"type": "transcript", "text": tr.text or "", "final": bool(tr.finished), "language": tr.language_code}


_model_cache: dict[str, str] = {}


async def pick_gemini_model(api_key: str) -> str:
    """GEMINI_LIVE_MODEL if set, else the newest model the key can open a Live session with."""
    if os.getenv("GEMINI_LIVE_MODEL"):
        return os.environ["GEMINI_LIVE_MODEL"]
    if api_key not in _model_cache:
        from google import genai

        names = [m.name.removeprefix("models/") async for m in await genai.Client(api_key=api_key).aio.models.list()
                 if "bidiGenerateContent" in (m.supported_actions or [])]
        if not names:
            raise RuntimeError("This Gemini key has no Live models")
        # Prefer half-cascade "live" models (they transcribe without generating speech), newest first.
        names.sort(key=lambda n: ("native-audio" not in n, "live" in n, n), reverse=True)
        _model_cache[api_key] = names[0]
        log.info("Gemini Live model: %s (of %s)", names[0], names)
    return _model_cache[api_key]


def engine_name() -> str | None:
    """What transcribes on this server, for the page (no network calls)."""
    if os.getenv("STT_ENGINE") == "echo":
        return "echo (test)"
    if os.getenv("WHISPER_LOCAL_MODEL"):
        return "Whisper small (open source, on this server's CPU)"
    if os.getenv("WHISPER_URL") and os.getenv("WHISPER_TOKEN"):
        return "Whisper large-v3-turbo (open source, on our GPU)"
    if os.getenv("GEMINI_API_KEY"):
        return "Gemini Live"
    return None


async def make_engine():
    """The configured engine, or None when speech to text isn't set up on this server.
    Order: STT_ENGINE=echo (tests), open-source Whisper (WHISPER_URL + WHISPER_TOKEN), then Gemini Live."""
    if os.getenv("STT_ENGINE") == "echo":
        return Echo()
    if os.getenv("WHISPER_LOCAL_MODEL"):
        return LocalWhisperStream()
    if os.getenv("WHISPER_URL") and os.getenv("WHISPER_TOKEN"):
        return WhisperStream(os.environ["WHISPER_URL"], os.environ["WHISPER_TOKEN"])
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    return GeminiLive(key, await pick_gemini_model(key))
