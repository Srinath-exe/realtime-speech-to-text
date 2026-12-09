"""Real-time speech to text engines.

The browser streams 16 kHz mono 16-bit PCM to our WebSocket; an engine turns it into text as it arrives.

  GeminiLive  Google's Gemini Live API (the assignment's suggested free service). Audio is streamed into a Live
              session with input transcription on; we forward its transcription of what the user said, which
              handles Hindi, English and code-mixed speech without being told the language. The model's own
              replies are ignored.
  Echo        A stand-in for tests and local development without a key: one word per second of audio.

An engine is an async context manager with send(pcm), end() and events(), which yields
{"text": <new text>, "final": <the speaker finished a turn>, "language": <BCP-47 code or None>}.
"""
import asyncio
import logging
import os
from typing import AsyncIterator

log = logging.getLogger("stt")

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2

SILENT_INSTRUCTION = (
    "You are a transcription service. Never answer, never speak, never comment. "
    "The user's speech is transcribed separately; you produce nothing."
)


class Echo:
    """Emits one placeholder word per second of audio received (no network, deterministic)."""

    def __init__(self):
        self._q: asyncio.Queue = asyncio.Queue()
        self._bytes = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, pcm: bytes):
        before = self._bytes // BYTES_PER_SECOND
        self._bytes += len(pcm)
        for _ in range(self._bytes // BYTES_PER_SECOND - before):
            await self._q.put({"text": "shabd ", "final": False, "language": "hi-IN"})

    async def end(self):
        await self._q.put({"text": "", "final": True, "language": "hi-IN"})
        await self._q.put(None)

    async def events(self) -> AsyncIterator[dict]:
        while (ev := await self._q.get()) is not None:
            yield ev


class GeminiLive:
    """Streams audio into a Gemini Live session and yields its input transcription."""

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
                    yield {"text": tr.text or "", "final": bool(tr.finished), "language": tr.language_code}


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


async def make_engine():
    """The configured engine, or None when speech to text isn't set up on this server."""
    if os.getenv("STT_ENGINE") == "echo":
        return Echo()
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    return GeminiLive(key, await pick_gemini_model(key))
