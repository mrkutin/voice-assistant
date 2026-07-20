"""TTS engine abstraction with Silero, Edge TTS, and SaluteSpeech backends.

Synthesizes Russian speech from text. All engines output 8 kHz 16-bit
signed PCM mono — native telephony format.
"""

import asyncio
import io
import logging
import threading
import time

import httpx
import numpy as np

logger = logging.getLogger("tts")

SAMPLE_RATE = 8000


class SileroTTSEngine:
    """Text-to-speech engine using Silero TTS v5."""

    def __init__(self, speaker: str = "xenia"):
        self.speaker = speaker
        self._model = None
        self._lock = threading.Lock()

    def load(self):
        """Load the Silero TTS model. Call once at startup."""
        import torch

        logger.info("Loading Silero TTS v5 (speaker=%s)...", self.speaker)
        t0 = time.monotonic()
        self._model, _ = torch.hub.load(
            repo_or_dir="snakers4/silero-models",
            model="silero_tts",
            language="ru",
            speaker="v4_ru",  # v4_ru model package includes v5 voices
            trust_repo=True,
        )
        elapsed = time.monotonic() - t0
        logger.info("Silero TTS loaded in %.1fs", elapsed)

        # Warm up: first inferences trigger JIT compilation, allocations etc.
        # Run two passes — short and long — to cover all internal code paths.
        logger.info("Warming up TTS...")
        t0 = time.monotonic()
        self._model.apply_tts(text="Тест.", speaker=self.speaker, sample_rate=SAMPLE_RATE)
        self._model.apply_tts(
            text="Я вас услышал: это прогрев синтеза речи.",
            speaker=self.speaker,
            sample_rate=SAMPLE_RATE,
        )
        logger.info("TTS warmup done in %.2fs", time.monotonic() - t0)

    def synthesize(self, text: str) -> bytes:
        """Synthesize text to raw PCM bytes (8 kHz, 16-bit, mono)."""
        if not text:
            return b""

        try:
            t0 = time.monotonic()
            with self._lock:
                audio_tensor = self._model.apply_tts(
                    text=text,
                    speaker=self.speaker,
                    sample_rate=SAMPLE_RATE,
                )
            inference_time = time.monotonic() - t0

            # Convert float32 tensor [-1, 1] to int16 PCM bytes
            audio_np = audio_tensor.numpy()
            audio_np = np.clip(audio_np, -1.0, 1.0)
            pcm_int16 = (audio_np * 32767).astype(np.int16)
            pcm_bytes = pcm_int16.tobytes()

            audio_duration = len(pcm_int16) / SAMPLE_RATE
            logger.info(
                "TTS: '%s' → %.1fs audio, %.2fs inference",
                text[:80],
                audio_duration,
                inference_time,
            )
            return pcm_bytes

        except Exception:
            logger.exception("TTS synthesis failed for text: '%s'", text[:80])
            return b""


class EdgeTTSEngine:
    """Text-to-speech engine using Microsoft Edge TTS (cloud)."""

    # No lock needed: each synthesize() call creates its own Communicate
    # instance and event loop — no shared mutable state between calls.

    def __init__(self, voice: str = "ru-RU-DmitryNeural"):
        self.voice = voice

    def load(self):
        """Warmup: run one test synthesis to verify connectivity.

        Runs in a separate thread because synthesize() creates its own event
        loop, which cannot be started inside an already-running loop (the main
        asyncio.run() loop on the calling thread).
        """
        import concurrent.futures

        logger.info("Initializing Edge TTS (voice=%s)...", self.voice)
        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.synthesize, "Тест.").result(timeout=20)
        elapsed = time.monotonic() - t0
        if result:
            logger.info("Edge TTS ready in %.2fs", elapsed)
        else:
            raise RuntimeError("Edge TTS warmup failed — no audio produced")

    def synthesize(self, text: str) -> bytes:
        """Synthesize text to raw PCM bytes (8 kHz, 16-bit, mono)."""
        if not text:
            return b""

        try:
            from pydub import AudioSegment

            t0 = time.monotonic()

            # edge_tts is async — run in a fresh event loop from the thread pool
            mp3_data = self._synthesize_mp3(text)

            if not mp3_data:
                logger.warning("Edge TTS returned empty audio for: '%s'", text[:80])
                return b""

            # Convert MP3 → PCM 8kHz 16-bit mono via pydub (uses ffmpeg)
            segment = AudioSegment.from_mp3(io.BytesIO(mp3_data))
            segment = segment.set_frame_rate(SAMPLE_RATE).set_channels(1).set_sample_width(2)
            pcm_bytes = segment.raw_data

            inference_time = time.monotonic() - t0
            audio_duration = len(pcm_bytes) / (SAMPLE_RATE * 2)  # 2 bytes per sample
            logger.info(
                "TTS: '%s' → %.1fs audio, %.2fs total (Edge TTS)",
                text[:80],
                audio_duration,
                inference_time,
            )
            return pcm_bytes

        except Exception:
            logger.exception("Edge TTS synthesis failed for text: '%s'", text[:80])
            return b""

    def _synthesize_mp3(self, text: str) -> bytes:
        """Collect MP3 bytes from edge_tts streaming API."""
        import edge_tts  # lazy import: only loaded when EdgeTTSEngine is used

        async def _stream():
            communicate = edge_tts.Communicate(text, self.voice)
            chunks = []
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        # Create a new event loop for this thread (we're called from
        # ThreadPoolExecutor, so asyncio.run() would work too, but
        # new_event_loop + run_until_complete is more explicit)
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                asyncio.wait_for(_stream(), timeout=15.0)
            )
        finally:
            loop.close()


class SaluteSpeechTTS:
    """Text-to-speech engine using SaluteSpeech cloud API."""

    def __init__(self, voice: str = "Bys_8000", auth=None):
        self.voice = voice
        self._auth = auth

    def load(self):
        import concurrent.futures

        logger.info("Initializing SaluteSpeech TTS (voice=%s)...", self.voice)
        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.synthesize, "Тест.").result(timeout=20)
        elapsed = time.monotonic() - t0
        if result:
            logger.info("SaluteSpeech TTS ready in %.2fs", elapsed)
        else:
            raise RuntimeError("SaluteSpeech TTS warmup failed — no audio produced")

    def synthesize(self, text: str) -> bytes:
        if not text:
            return b""

        try:
            t0 = time.monotonic()
            loop = asyncio.new_event_loop()
            try:
                pcm_bytes = loop.run_until_complete(self._synthesize_async(text))
            finally:
                loop.close()

            inference_time = time.monotonic() - t0
            audio_duration = len(pcm_bytes) / (SAMPLE_RATE * 2)
            logger.info(
                "TTS: '%s' → %.1fs audio, %.2fs total (SaluteSpeech)",
                text[:80],
                audio_duration,
                inference_time,
            )
            return pcm_bytes

        except Exception:
            logger.exception("SaluteSpeech TTS failed for text: '%s'", text[:80])
            return b""

    async def _synthesize_async(self, text: str) -> bytes:
        token = await self._auth.get_token()
        # Auto-detect SSML: if text starts with <speak>, use application/ssml
        is_ssml = text.strip().startswith("<speak>")
        content_type = "application/ssml" if is_ssml else "application/text"
        async with httpx.AsyncClient(verify=False, timeout=15) as client:
            resp = await client.post(
                "https://smartspeech.sber.ru/rest/v1/text:synthesize",
                params={"format": "pcm16", "voice": self.voice},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": content_type,
                },
                content=text.encode("utf-8"),
            )
            resp.raise_for_status()

        raw = resp.content

        # format=pcm16 returns raw PCM; wav16 returns WAV with 44-byte header
        # If we got a WAV header, strip it
        if raw[:4] == b"RIFF" and len(raw) > 44:
            raw = raw[44:]

        return raw


def create_tts_engine(engine: str, speaker: str, auth=None):
    """Factory: create the appropriate TTS engine.

    Args:
        engine: "silero", "edge", or "salute".
        speaker: Speaker/voice name (engine-specific).
        auth: SaluteSpeechAuth instance (required for "salute").

    Returns:
        An engine instance with load() and synthesize(text) methods.
    """
    engine = engine.lower().strip()
    if engine == "silero":
        return SileroTTSEngine(speaker=speaker)
    elif engine == "edge":
        return EdgeTTSEngine(voice=speaker)
    elif engine == "salute":
        return SaluteSpeechTTS(voice=speaker, auth=auth)
    else:
        raise ValueError(f"Unknown TTS engine: '{engine}'. Use 'silero', 'edge', or 'salute'.")
