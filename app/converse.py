"""Conversation mode: hear, think, talk back, and stop talking when interrupted (full duplex).

    microphone -> WhisperStream (our GPU)  -> what the user said, once they pause
               -> an open-weight LLM on Cerebras (gpt-oss-120b or Qwen), streamed token by token
               -> Piper (this server), one sentence at a time, so the first sentence plays while the rest is written
               -> the browser, as 16-bit PCM

The microphone keeps streaming while the bot talks. When the speaker starts talking again (the voice-activity
detector hears 300 ms of speech) the reply in progress is cancelled and the browser is told to stop playing it.

A Conversation is an engine like the ones in app/stt.py: send(pcm), end(), events(). Besides their events it yields
  {"type": "user", "text", "language"}             a finished user turn
  {"type": "bot", "text"}                          the next piece of the reply as it's written
  {"type": "bot_done", "interrupted": bool}
  {"type": "audio", "pcm": bytes}                  sent to the browser as a binary frame (RATE Hz, 16-bit mono)
  {"type": "interrupted"}                          stop playing now
  {"type": "metrics", "turn", "eou_ms", "stt_ms", "gpu_ms", "llm_ms", "tts_ms", "total_ms", "tokens"}
      total = from the end of the user's speech to the first audio of the reply being ready
"""
import asyncio
import json
import logging
import os
import re
import time
from typing import AsyncIterator, Callable

from app import stt, tts
from app.stt import ms

log = logging.getLogger("converse")

RATE = tts.RATE
HISTORY = 16              # messages of context sent to the LLM
SYSTEM = (
    "You are Bolo, a friendly voice assistant in a live spoken conversation. The user's words come from speech "
    "recognition and may contain small mistakes; guess what they meant. Reply in the language the user spoke: Hindi "
    "in Devanagari script (even if their Hindi reached you in Latin letters), English in English, and Hinglish the "
    "same way, Hindi words in Devanagari and English words in English. Your reply is read aloud by a speech "
    "synthesiser, so keep it to one to three short sentences, with no lists, markdown, emoji or links. If the user "
    "interrupts you, simply follow what they say next."
)

LLMS = {   # Cerebras model id -> label and request options
    "gpt-oss-120b": {"label": "gpt-oss-120b (OpenAI, open weights)", "options": {"reasoning_effort": "low"}},
    "qwen-3.8-27b": {"label": "Qwen 3.8 27B (Alibaba, open weights)", "options": {"reasoning_effort": "none"}},
}
DEFAULT_LLM = os.getenv("LLM_MODEL", "gpt-oss-120b")


class CerebrasChat:
    """Streams a chat completion from Cerebras (OpenAI-compatible API) and yields the text as it arrives."""

    URL = "https://api.cerebras.ai/v1/chat/completions"

    def __init__(self, api_key: str, model: str, transport=None):
        import httpx

        self.model = model
        self.tokens = 0   # completion tokens of the last reply
        self._http = httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"}, timeout=30, transport=transport)

    async def aclose(self):
        await self._http.aclose()

    async def stream(self, messages: list[dict]) -> AsyncIterator[str]:
        body = {"model": self.model, "stream": True, "max_completion_tokens": 600, "temperature": 0.4,
                "messages": [{"role": "system", "content": SYSTEM}, *messages], **LLMS[self.model]["options"]}
        self.tokens = 0
        async with self._http.stream("POST", self.URL, json=body) as r:
            if r.status_code != 200:
                raise RuntimeError(f"LLM error {r.status_code}: {(await r.aread())[:200].decode(errors='replace')}")
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[6:])
                if chunk.get("usage"):
                    self.tokens = chunk["usage"].get("completion_tokens", 0)
                for choice in chunk.get("choices", []):
                    if text := (choice.get("delta") or {}).get("content"):
                        yield text


class EchoChat:
    """Stand-in LLM for tests: a fixed two-sentence reply."""

    model, tokens = "echo", 3

    async def aclose(self):
        pass

    async def stream(self, messages: list[dict]) -> AsyncIterator[str]:
        for piece in ("ठीक है, ", "समझ गया। ", "Anything else?"):
            yield piece


def echo_voice(text: str) -> bytes:
    return b"\x00\x00" * (RATE // 10)   # 100 ms of silence per sentence


_SENTENCE_END = re.compile(r"[.!?।॥]+[\"')\]]*\s|\n")
_MARKUP = re.compile(r"[*_#`~>|]|\[|\]|\(https?://\S+\)")


def next_sentence(buf: str, first: bool) -> int:
    """Where to cut the next piece to speak out of the text so far, or 0 if not yet. The first piece may end at a
    comma, so the reply starts playing sooner."""
    m = _SENTENCE_END.search(buf)
    if m:
        return m.end()
    if first and len(buf) > 40 and (i := buf.find(", ", 25)) > 0:
        return i + 2
    if len(buf) > 220 and (i := buf.rfind(" ", 0, 200)) > 0:
        return i + 1
    return 0


def echo_of(heard: str, said: str) -> bool:
    """True when what the microphone heard is mostly the bot's own words (speaker echo that got past the browser's
    echo cancellation): those must not become a user turn, or the bot would answer itself."""
    words = re.findall(r"\w+", heard.lower())
    said_words = set(re.findall(r"\w+", said.lower()))
    return bool(words) and sum(w in said_words for w in words) / len(words) >= 0.6


_tts_slots = asyncio.Semaphore(2)   # Piper runs on the CPU; two syntheses at a time across all conversations


class Conversation:
    ends_after_end = True

    def __init__(self, ear, brain, voice: Callable[[str], bytes]):
        self._ear, self._brain, self._voice = ear, brain, voice
        self._out: asyncio.Queue = asyncio.Queue()
        self._history: list[dict] = []
        self._reply: asyncio.Task | None = None
        self._listen: asyncio.Task | None = None
        self._speaking_until = 0.0     # when the browser will have played the audio sent so far (estimate)
        self._last_said = ""           # the latest reply, to recognise echo
        self._turn = 0

    async def __aenter__(self):
        await self._ear.__aenter__()
        self._listen = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc):
        for task in (self._reply, self._listen):
            if task and not task.done():
                task.cancel()
        await self._brain.aclose()
        await self._ear.__aexit__(*exc)
        return False

    async def send(self, pcm: bytes):
        await self._ear.send(pcm)

    async def end(self):
        await self._ear.end()

    async def events(self) -> AsyncIterator[dict]:
        while (ev := await self._out.get()) is not None:
            yield ev

    # ----- listening -----
    def _bot_busy(self) -> bool:
        return bool(self._reply and not self._reply.done()) or time.monotonic() < self._speaking_until

    async def _barge_in(self):
        if self._bot_busy():
            if self._reply and not self._reply.done():
                self._reply.cancel()
                await asyncio.gather(self._reply, return_exceptions=True)
            self._speaking_until = 0.0
            await self._out.put({"type": "interrupted"})

    async def _run(self):
        try:
            async for ev in self._ear.events():
                kind = ev["type"]
                if kind == "vad" and ev["speaking"]:
                    await self._barge_in()
                    await self._out.put(ev)
                elif kind == "transcript":
                    heard = ev["text"].strip()
                    if not heard:
                        continue
                    if time.monotonic() < self._speaking_until + 2 and echo_of(heard, self._last_said):
                        await self._out.put({"type": "note", "text": f"ignored (the bot's own voice): {heard}"})
                        continue
                    await self._barge_in()
                    self._turn += 1
                    self._history.append({"role": "user", "content": heard})
                    await self._out.put({"type": "user", "text": heard, "language": ev.get("language")})
                    self._reply = asyncio.create_task(self._answer(self._turn, ev.get("_t_end"), ev.get("_timing") or {}))
                elif kind == "metrics":
                    pass   # the hearing's own timings: joined with the reply's in _answer instead
                else:
                    await self._out.put(ev)   # partial, status, error, vad off
            if self._reply:   # the user pressed stop: no more replies
                self._reply.cancel()
                await asyncio.gather(self._reply, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("conversation")
            await self._out.put({"type": "error", "message": f"The conversation failed: {e}"})
        finally:
            await self._out.put(None)

    # ----- answering -----
    async def _answer(self, turn: int, t_end: float | None, stt_metrics: dict):
        said, first_token, first_audio, tts_first = "", None, None, None
        sentences: asyncio.Queue = asyncio.Queue()
        t0 = time.monotonic()

        async def speak():
            nonlocal first_audio, tts_first
            while (sentence := await sentences.get()) is not None:
                clean = _MARKUP.sub("", sentence).strip()
                if not clean:
                    continue
                t = time.monotonic()
                async with _tts_slots:
                    audio = await asyncio.to_thread(self._voice, clean)
                if first_audio is None:
                    first_audio, tts_first = time.monotonic(), time.monotonic() - t
                    m = {"type": "metrics", "turn": turn, "eou_ms": stt_metrics.get("eou_ms"),
                         "stt_ms": stt_metrics.get("stt_ms"), "gpu_ms": stt_metrics.get("gpu_ms"),
                         "llm_ms": ms(first_token - t0) if first_token else None, "tts_ms": ms(tts_first),
                         "total_ms": ms(first_audio - t_end) if t_end else None, "llm": self._brain.model}
                    await self._out.put(m)
                now = time.monotonic()
                self._speaking_until = max(now, self._speaking_until) + len(audio) / 2 / RATE
                await self._out.put({"type": "audio", "pcm": audio})

        speaker = asyncio.create_task(speak())
        interrupted = True
        try:
            buf, cut_any = "", False
            async for piece in self._brain.stream(self._history[-HISTORY:]):
                if first_token is None:
                    first_token = time.monotonic()
                said += piece
                buf += piece
                await self._out.put({"type": "bot", "text": piece})
                while cut := next_sentence(buf, first=not cut_any):
                    await sentences.put(buf[:cut])
                    buf, cut_any = buf[cut:], True
            await sentences.put(buf)
            await sentences.put(None)
            await speaker
            interrupted = False
        except asyncio.CancelledError:
            speaker.cancel()
            raise
        except Exception as e:
            speaker.cancel()
            log.exception("reply")
            await self._out.put({"type": "error", "message": f"The reply failed: {e}"})
        finally:
            self._last_said = said
            if said:
                self._history.append({"role": "assistant", "content": said + (" …" if interrupted else "")})
            await self._out.put({"type": "bot_done", "interrupted": interrupted, "tokens": self._brain.tokens})


# ----- what this server can do -----
def llm_options() -> list[dict]:
    if os.getenv("STT_ENGINE") == "echo":
        return [{"id": "echo", "label": "echo (test)"}]
    if not os.getenv("CEREBRAS_API_KEY"):
        return []
    return [{"id": k, "label": v["label"]} for k, v in sorted(LLMS.items(), key=lambda kv: kv[0] != DEFAULT_LLM)]


async def make_conversation(llm: str | None):
    """A Conversation, or None when this server can't hold one (no hearing, LLM or voice configured)."""
    if os.getenv("STT_ENGINE") == "echo":
        return Conversation(stt.Echo(finals=True), EchoChat(), echo_voice)
    model = llm or DEFAULT_LLM
    if model not in LLMS or not os.getenv("CEREBRAS_API_KEY") or not tts.available():
        return None
    if os.getenv("WHISPER_LOCAL_MODEL"):
        ear = stt.LocalWhisperStream()
    elif os.getenv("WHISPER_URL") and os.getenv("WHISPER_TOKEN"):
        ear = stt.WhisperStream(os.environ["WHISPER_URL"], os.environ["WHISPER_TOKEN"])
    else:
        return None
    return Conversation(ear, CerebrasChat(os.environ["CEREBRAS_API_KEY"], model), tts.pcm)
