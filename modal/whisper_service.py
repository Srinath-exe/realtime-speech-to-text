"""Open-source speech recognition on a GPU that sleeps when idle: Whisper large-v3-turbo (faster-whisper,
CTranslate2 float16) on one Modal L4.

The Bolo server cuts the microphone stream into utterances and POSTs each one here (and the growing utterance about
once a second for live partial text). The container stays up 5 minutes after the last request, then scales to zero,
so GPU time is paid only while someone is talking. At most one container runs (a hard cap on spend).

Deploy:
    modal secret create bolo-whisper WHISPER_TOKEN=<random string>     # once; the same token goes in Bolo's .env
    modal deploy modal/whisper_service.py
"""
from __future__ import annotations

import modal

MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"


def download():
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL, local_dir="/model")


image = (
    modal.Image.from_registry("nvidia/cuda:12.4.1-cudnn-runtime-ubuntu22.04", add_python="3.11")
    .pip_install("faster-whisper==1.2.1", "ctranslate2==4.8.5", "huggingface_hub", "fastapi[standard]", "numpy")
    .run_function(download)  # weights baked into the image: no download on a cold start
)
app = modal.App("bolo-whisper", image=image)

with image.imports():
    from fastapi import HTTPException, Request


@app.cls(gpu="L4", scaledown_window=300, max_containers=1, timeout=120,
         secrets=[modal.Secret.from_name("bolo-whisper")])
@modal.concurrent(max_inputs=4)
class Whisper:
    @modal.enter()
    def load(self):
        from faster_whisper import WhisperModel

        self.model = WhisperModel("/model", device="cuda", compute_type="float16")
        # Warm the kernels so the first real request is as fast as the rest.
        import numpy as np
        list(self.model.transcribe(np.zeros(16000, dtype=np.float32), beam_size=1)[0])

    @modal.fastapi_endpoint(method="POST", docs=False)
    async def transcribe(self, request: Request):
        """Body: 16 kHz mono 16-bit PCM. Headers: Authorization: Bearer <token>; optional X-Prompt (earlier text,
        URL-encoded) to keep spelling and script consistent across utterances. Returns {text, language, seconds}."""
        import asyncio
        import time
        import urllib.parse

        import numpy as np

        _check(request)
        pcm = await request.body()
        if not pcm:
            return {"text": "", "language": None, "seconds": 0}
        audio = np.frombuffer(pcm[: 30 * 32000], dtype=np.int16).astype(np.float32) / 32768
        prompt = urllib.parse.unquote(request.headers.get("x-prompt", "")) or None
        language = request.headers.get("x-language") or None   # e.g. "hi"; default: detect

        def run():
            segments, info = self.model.transcribe(
                audio, beam_size=1, vad_filter=False, condition_on_previous_text=False,
                initial_prompt=prompt, without_timestamps=True, language=language,
            )
            text = " ".join(s.text.strip() for s in segments).strip()
            return text, info.language

        t = time.perf_counter()
        text, language = await asyncio.to_thread(run)   # the GPU work runs off the event loop
        return {"text": text, "language": language, "seconds": round(time.perf_counter() - t, 3)}

    @modal.fastapi_endpoint(method="GET", docs=False)
    def health(self, request: Request):
        """Hitting this wakes the GPU (the Bolo server calls it when someone presses the mic)."""
        _check(request)
        return {"ok": True}


def _check(request) -> None:
    import os
    import secrets

    if not secrets.compare_digest(request.headers.get("authorization", ""), f"Bearer {os.environ['WHISPER_TOKEN']}"):
        raise HTTPException(401, "bad token")
