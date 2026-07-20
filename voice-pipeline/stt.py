"""STT engine abstraction with GigaAM and SaluteSpeech backends.

GigaAM: local model, transcribes via model.transcribe(path).
SaluteSpeech: cloud API, sends raw PCM to smartspeech.sber.ru.
Both accept 8 kHz 16-bit PCM and return transcribed text.
"""

import asyncio
import logging
import os
import struct
import tempfile
import threading
import time

import httpx

logger = logging.getLogger("stt")

SAMPLE_RATE = 8000


class STTEngine:
    """Speech-to-text engine using GigaAM v3."""

    def __init__(self, model_name: str = "v3_e2e_rnnt"):
        self.model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    def load(self):
        """Load the GigaAM model. Call once at startup."""
        import gigaam

        logger.info("Loading GigaAM model '%s'...", self.model_name)
        t0 = time.monotonic()
        self._model = gigaam.load_model(self.model_name)
        elapsed = time.monotonic() - t0
        logger.info("GigaAM model loaded in %.1fs", elapsed)

    def transcribe(self, pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> str:
        """Transcribe raw PCM audio bytes to text.

        Writes PCM to a temp WAV file, calls model.transcribe(path),
        and returns the transcribed text.

        Args:
            pcm_bytes: Raw signed 16-bit PCM audio.
            sample_rate: Sample rate of the audio (default 8000 Hz).

        Returns:
            Transcribed text string, or empty string on failure.
        """
        if not pcm_bytes:
            return ""

        audio_duration = len(pcm_bytes) / 2 / sample_rate
        tmp_path = None

        try:
            # Write PCM to temp WAV file
            with tempfile.NamedTemporaryFile(
                suffix=".wav", delete=False
            ) as tmp:
                tmp_path = tmp.name
                _write_wav(tmp, pcm_bytes, sample_rate)

            # Transcribe — returns plain str (lock for thread safety)
            t0 = time.monotonic()
            with self._lock:
                text = self._model.transcribe(tmp_path)
            inference_time = time.monotonic() - t0
            text = text.strip()
            rtf = inference_time / audio_duration if audio_duration > 0 else 0

            logger.info(
                "STT: %.1fs audio, %.2fs inference, RTF=%.2f, text='%s'",
                audio_duration,
                inference_time,
                rtf,
                text,
            )
            return text

        except Exception:
            logger.exception("STT transcription failed")
            return ""
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


class SaluteSpeechSTT:
    """Speech-to-text engine using SaluteSpeech cloud API."""

    def __init__(self, auth):
        self._auth = auth

    def load(self):
        logger.info("SaluteSpeech STT ready (cloud API)")

    def transcribe(self, pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> str:
        if not pcm_bytes:
            return ""

        audio_duration = len(pcm_bytes) / 2 / sample_rate

        try:
            t0 = time.monotonic()
            # Called from ThreadPoolExecutor — need a new event loop
            loop = asyncio.new_event_loop()
            try:
                text = loop.run_until_complete(
                    self._transcribe_async(pcm_bytes, sample_rate)
                )
            finally:
                loop.close()

            inference_time = time.monotonic() - t0
            rtf = inference_time / audio_duration if audio_duration > 0 else 0
            logger.info(
                "STT: %.1fs audio, %.2fs inference, RTF=%.2f, text='%s' (SaluteSpeech)",
                audio_duration,
                inference_time,
                rtf,
                text,
            )
            return text

        except Exception:
            logger.exception("SaluteSpeech STT failed")
            return ""

    async def _transcribe_async(self, pcm_bytes: bytes, sample_rate: int) -> str:
        token = await self._auth.get_token()
        async with httpx.AsyncClient(verify=False, timeout=15) as client:
            resp = await client.post(
                "https://smartspeech.sber.ru/rest/v1/speech:recognize",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": f"audio/x-pcm;bit=16;rate={sample_rate}",
                },
                content=pcm_bytes,
            )
            resp.raise_for_status()

        data = resp.json()
        # Response: {"result": ["transcribed text"], "status": 200}
        # or {"result": [{"text": "..."}], ...}
        result = data.get("result", [])
        if not result:
            return ""
        item = result[0]
        if isinstance(item, str):
            return item.strip()
        if isinstance(item, dict):
            return item.get("normalized_text", item.get("text", "")).strip()
        return ""


def _write_wav(f, pcm_bytes: bytes, sample_rate: int):
    """Write a minimal WAV header + PCM data."""
    num_channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * num_channels * bits_per_sample // 8
    block_align = num_channels * bits_per_sample // 8
    data_size = len(pcm_bytes)
    file_size = 36 + data_size

    # RIFF header
    f.write(b"RIFF")
    f.write(struct.pack("<I", file_size))
    f.write(b"WAVE")

    # fmt chunk
    f.write(b"fmt ")
    f.write(struct.pack("<I", 16))  # chunk size
    f.write(struct.pack("<H", 1))  # PCM format
    f.write(struct.pack("<H", num_channels))
    f.write(struct.pack("<I", sample_rate))
    f.write(struct.pack("<I", byte_rate))
    f.write(struct.pack("<H", block_align))
    f.write(struct.pack("<H", bits_per_sample))

    # data chunk
    f.write(b"data")
    f.write(struct.pack("<I", data_size))
    f.write(pcm_bytes)
