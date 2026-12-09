FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Piper voices (open-source TTS): Hindi for Devanagari text, English for Latin script.
ARG PIPER=https://huggingface.co/rhasspy/piper-voices/resolve/main
RUN mkdir voices && python - <<'PY'
import urllib.request
for v in ["hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium", "en/en_US/hfc_female/medium/en_US-hfc_female-medium"]:
    for ext in (".onnx", ".onnx.json"):
        urllib.request.urlretrieve(f"https://huggingface.co/rhasspy/piper-voices/resolve/main/{v}{ext}", "voices/" + v.split("/")[-1] + ext)
PY
ENV VOICES_DIR=/srv/voices
# Speech recognition: Whisper base.en (open source, English), run on this server's CPU with faster-whisper (int8).
RUN python -c "from faster_whisper import download_model; download_model('base.en', output_dir='/srv/whisper-base-en')"
ENV WHISPER_LOCAL_MODEL=/srv/whisper-base-en
COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
