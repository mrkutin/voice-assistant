"""Silero VAD wrapper for streaming speech detection.

Processes 8 kHz 16-bit PCM audio frames and detects speech boundaries
using a state machine: IDLE → SPEAKING → SPEECH_END.
"""

import collections
import enum
import logging

import numpy as np
import torch

logger = logging.getLogger("vad")

# Silero VAD frame size for 8 kHz: 256 samples = 512 bytes = 32 ms
FRAME_SAMPLES = 256
FRAME_BYTES = FRAME_SAMPLES * 2  # 16-bit PCM
SAMPLE_RATE = 8000


class State(enum.Enum):
    IDLE = "IDLE"
    SPEAKING = "SPEAKING"
    SPEECH_END = "SPEECH_END"


class SileroVAD:
    """Streaming VAD using Silero ONNX model (8 kHz native)."""

    def __init__(
        self,
        threshold: float = 0.5,
        min_silence_ms: int = 300,
        speech_pad_ms: int = 100,
        min_speech_ms: int = 250,
        max_speech_s: float = 25.0,
    ):
        self.threshold = threshold
        self.min_silence_ms = min_silence_ms
        self.speech_pad_ms = speech_pad_ms
        self.min_speech_ms = min_speech_ms
        self.max_speech_s = max_speech_s

        self._model = None
        self._state = State.IDLE

        # Audio buffers
        self._speech_buf = bytearray()
        self._silence_frames = 0
        self._speech_frames = 0

        # Pre-speech ring buffer: keeps recent frames so we don't clip word beginnings
        pad_frames = max(1, int(speech_pad_ms / 32))  # 32 ms per frame
        self._pre_speech = collections.deque(maxlen=pad_frames)

        # Derived constants
        self._min_silence_frames = max(1, int(min_silence_ms / 32))
        self._min_speech_frames = max(1, int(min_speech_ms / 32))
        self._max_speech_frames = int(max_speech_s * 1000 / 32)

    def load(self):
        """Load the Silero VAD ONNX model. Call once at startup."""
        from silero_vad import load_silero_vad

        self._model = load_silero_vad(onnx=True)
        logger.info("Silero VAD loaded (ONNX, 8 kHz)")

    @property
    def state(self) -> State:
        return self._state

    def process_frame(self, pcm_bytes: bytes) -> State:
        """Process one VAD frame (512 bytes / 256 samples at 8 kHz).

        Returns the current state after processing.
        """
        if len(pcm_bytes) != FRAME_BYTES:
            raise ValueError(f"Expected {FRAME_BYTES} bytes, got {len(pcm_bytes)}")

        # Convert to float32 tensor normalized to [-1, 1]
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        tensor = torch.from_numpy(samples)

        prob = self._model(tensor, SAMPLE_RATE).item()
        is_speech = prob >= self.threshold

        if self._state == State.IDLE:
            self._pre_speech.append(pcm_bytes)
            if is_speech:
                self._state = State.SPEAKING
                self._speech_frames = 1
                self._silence_frames = 0
                # Flush pre-speech buffer into speech buffer
                self._speech_buf = bytearray()
                for frame in self._pre_speech:
                    self._speech_buf.extend(frame)
                self._pre_speech.clear()
                logger.debug("Speech start (prob=%.2f)", prob)

        elif self._state == State.SPEAKING:
            self._speech_buf.extend(pcm_bytes)
            self._speech_frames += 1

            if is_speech:
                self._silence_frames = 0
            else:
                self._silence_frames += 1

            # Check max speech duration
            if self._speech_frames >= self._max_speech_frames:
                logger.info(
                    "Max speech duration reached (%ds)", self.max_speech_s
                )
                self._state = State.SPEECH_END

            # Check end-of-speech (enough silence)
            elif self._silence_frames >= self._min_silence_frames:
                if self._speech_frames >= self._min_speech_frames:
                    speech_ms = self._speech_frames * 32
                    logger.debug("Speech end (duration=%dms)", speech_ms)
                    self._state = State.SPEECH_END
                else:
                    # Too short — noise/click, discard
                    logger.debug(
                        "Discarding short utterance (%d frames < %d min)",
                        self._speech_frames,
                        self._min_speech_frames,
                    )
                    self.reset_utterance()

        return self._state

    def get_speech_audio(self) -> bytes:
        """Return accumulated speech audio as raw PCM bytes."""
        return bytes(self._speech_buf)

    def get_speech_duration_ms(self) -> int:
        """Return duration of accumulated speech in milliseconds."""
        return len(self._speech_buf) // 2 * 1000 // SAMPLE_RATE

    def reset_utterance(self):
        """Reset for the next utterance (keep model state for VAD continuity)."""
        self._state = State.IDLE
        self._speech_buf = bytearray()
        self._silence_frames = 0
        self._speech_frames = 0
        self._pre_speech.clear()

    def reset(self):
        """Full reset for a new call (resets model internal state too)."""
        self.reset_utterance()
        if self._model is not None:
            self._model.reset_states()
