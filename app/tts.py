"""Text to speech with Piper, an open-source neural TTS that runs on the server's CPU (about 0.15 s per second of audio).

Transcripts mix scripts ("नमस्ते, मेरा नाम ... और मैं full stack AI engineer हूँ"), so the text is cut into runs of
Devanagari and of Latin script; each run is read by a voice for that script, and the pieces are joined into one WAV.
"""
import io
import os
import re
import wave
from functools import lru_cache
from pathlib import Path

VOICES_DIR = Path(os.getenv("VOICES_DIR", Path(__file__).resolve().parent.parent / "voices"))
VOICES = {
    "deva": os.getenv("TTS_HINDI_VOICE", "hi_IN-priyamvada-medium"),
    "latn": os.getenv("TTS_ENGLISH_VOICE", "en_US-hfc_female-medium"),
}
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_LETTER = re.compile(r"[^\W\d_]")


def available() -> bool:
    return all((VOICES_DIR / f"{v}.onnx").exists() for v in VOICES.values())


@lru_cache(maxsize=None)
def _voice(name: str):
    from piper import PiperVoice

    return PiperVoice.load(str(VOICES_DIR / f"{name}.onnx"))


def script_runs(text: str) -> list[tuple[str, str]]:
    """[(script, chunk)] where script is 'deva' or 'latn'; spaces, digits and punctuation stay with the run before."""
    runs: list[list[str]] = []
    for token in re.findall(r"\S+\s*", text):
        letters = _LETTER.findall(token)
        script = "deva" if any(_DEVANAGARI.match(c) for c in letters) else ("latn" if letters else None)
        if runs and (script is None or script == runs[-1][0]):
            runs[-1][1] += token
        else:
            runs.append([script or "latn", token])
    return [(s, t.strip()) for s, t in runs if t.strip()]


@lru_cache(maxsize=64)
def synthesize(text: str) -> bytes:
    """One WAV for the whole text (cached: the same transcript played twice is read once)."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        rate = None
        for script, chunk in script_runs(text):
            voice = _voice(VOICES[script])
            for part in voice.synthesize(chunk):
                if rate is None:
                    rate = part.sample_rate
                    w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
                w.writeframes(part.audio_int16_bytes)
        if rate is None:  # nothing speakable
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(22050)
    return out.getvalue()
