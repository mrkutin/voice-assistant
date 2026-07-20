FROM python:3.12-slim

# System dependencies: ffmpeg (GigaAM audio loading), libsndfile1 (audio I/O)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

RUN groupadd -r appuser && useradd -r -g appuser -d /home/appuser -m appuser

WORKDIR /app

# Install Python dependencies (CPU-only PyTorch to save ~1.5GB)
COPY requirements.txt ./
RUN pip install --no-cache-dir \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    -r requirements.txt

# Copy application code
COPY main.py healthcheck.py vad.py stt.py tts.py llm_client.py mcp_tools.py local_tools.py salute_auth.py goip_monitor.py sms_handler.py ./
RUN chown -R appuser:appuser /app

# Switch to appuser BEFORE downloading models so cache is owned correctly
USER appuser

ENV TORCH_HOME=/home/appuser/.cache/torch
ENV XDG_CACHE_HOME=/home/appuser/.cache

# Pre-download models during build for predictable startup
# Silero VAD ONNX model
RUN python -c "from silero_vad import load_silero_vad; load_silero_vad(onnx=True); print('Silero VAD OK')"
# GigaAM v3 model + tokenizer
RUN python -c "import gigaam; gigaam.load_model('v3_e2e_rnnt', device='cpu'); print('GigaAM OK')"
# Silero TTS v5 model
RUN python -c "import torch; torch.hub.load('snakers4/silero-models', model='silero_tts', language='ru', speaker='v4_ru', trust_repo=True); print('Silero TTS OK')"

EXPOSE 9092

HEALTHCHECK --interval=10s --timeout=3s --start-period=120s --retries=3 \
    CMD ["python", "healthcheck.py"]

CMD ["python", "-u", "main.py"]
