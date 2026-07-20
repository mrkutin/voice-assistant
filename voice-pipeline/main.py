"""AudioSocket server with VAD + STT + LLM + MCP tools + TTS pipeline.

Receives audio from Asterisk via AudioSocket protocol, detects speech
boundaries with Silero VAD, transcribes using GigaAM v3, sends text
to DeepSeek LLM (with MCP tool calling for smart home control),
synthesizes the response with TTS, and streams it back to the caller.
Phase 7 implementation — AI Agent with MCP tools.
"""

import asyncio
import concurrent.futures
import json
import logging
import os
import signal
import socket as _socket
import struct
import time
import uuid

from vad import SileroVAD, State as VADState, FRAME_BYTES as VAD_FRAME_BYTES
from stt import STTEngine, SaluteSpeechSTT
from tts import create_tts_engine
from llm_client import LLMClient
from mcp_tools import MCPMulti
from local_tools import LocalTools
from goip_monitor import monitor_goip
from sms_handler import SMSHandler

# AudioSocket packet types
TYPE_HANGUP = 0x00
TYPE_UUID = 0x01
TYPE_DTMF = 0x03
TYPE_AUDIO = 0x10
TYPE_ERROR = 0xFF

HEADER_SIZE = 3  # 1 byte type + 2 bytes length
MAX_PAYLOAD = 4096

# AudioSocket sends 320-byte packets (160 samples / 20ms at 8kHz)
AUDIOSOCKET_FRAME_BYTES = 320
AUDIOSOCKET_FRAME_DURATION = 0.020  # 20ms

HOST = os.environ.get("AUDIOSOCKET_HOST", "0.0.0.0")
PORT = int(os.environ.get("AUDIOSOCKET_PORT", "9092"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_FORMAT = os.environ.get("LOG_FORMAT", "json").lower()
READ_TIMEOUT = 30  # seconds — drop connection after silence

# STT config
STT_ENGINE = os.environ.get("STT_ENGINE", "gigaam")
STT_MODEL = os.environ.get("STT_MODEL", "v3_e2e_rnnt")
STT_WORKERS = int(os.environ.get("STT_WORKERS", "2"))

# TTS config
TTS_ENGINE = os.environ.get("TTS_ENGINE", "silero")
TTS_SPEAKER = os.environ.get("TTS_SPEAKER", "xenia")
TTS_WORKERS = int(os.environ.get("TTS_WORKERS", "1"))

# VAD config from env
VAD_THRESHOLD = float(os.environ.get("VAD_THRESHOLD", "0.5"))
VAD_MIN_SILENCE_MS = int(os.environ.get("VAD_MIN_SILENCE_MS", "300"))
VAD_SPEECH_PAD_MS = int(os.environ.get("VAD_SPEECH_PAD_MS", "100"))
VAD_MIN_SPEECH_MS = int(os.environ.get("VAD_MIN_SPEECH_MS", "250"))
VAD_MAX_SPEECH_S = float(os.environ.get("VAD_MAX_SPEECH_S", "25"))

# LLM config
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")

# SaluteSpeech config
SALUTE_CLIENT_SECRET = os.environ.get("SALUTE_CLIENT_SECRET", "")

# MCP config
MCP_SONOFF_URL = os.environ.get("MCP_SONOFF_URL", "")
MCP_MIKROTIK_URL = os.environ.get("MCP_MIKROTIK_URL", "")
MCP_API_KEY = os.environ.get("MCP_API_KEY", "")

# GOIP monitoring config
GOIP_HOST = os.environ.get("GOIP_HOST", "")
GOIP_USER = os.environ.get("GOIP_USER", "admin")
GOIP_PASSWORD = os.environ.get("GOIP_PASSWORD", "admin")

# SMS config
SMS_ENABLED = os.environ.get("SMS_ENABLED", "false").lower() == "true"
SMS_PORT = int(os.environ.get("SMS_PORT", "44444"))
SMS_WHITELIST = os.environ.get("SMS_WHITELIST", "")
GOIP_SMS_PASSWORD = os.environ.get("GOIP_SMS_PASSWORD", "")

GREETING_TEXT = "Привет, это А'рчи! Чем могу помочь?"
READY_FLAG = "/tmp/voice-pipeline-ready"


class JSONFormatter(logging.Formatter):
    """Minimal JSON log formatter — no external dependencies."""

    def format(self, record):
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0]:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


_log_level = getattr(logging, LOG_LEVEL, logging.INFO)
_handler = logging.StreamHandler()
if LOG_FORMAT == "json":
    _handler.setFormatter(JSONFormatter())
else:
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logging.basicConfig(level=_log_level, handlers=[_handler])
logger = logging.getLogger("audiosocket")

# Global engines and thread pools (initialized in main)
stt_engine: STTEngine = None
stt_executor: concurrent.futures.ThreadPoolExecutor = None
tts_engine = None
tts_executor: concurrent.futures.ThreadPoolExecutor = None
llm_client: LLMClient = None
mcp_tools: MCPMulti = None
openai_tools: list[dict] = []


def _make_audio_packet(pcm_frame: bytes) -> bytes:
    """Wrap a PCM frame in an AudioSocket packet (type=0x10)."""
    return bytes([TYPE_AUDIO]) + struct.pack(">H", len(pcm_frame)) + pcm_frame


async def _send_audio(writer: asyncio.StreamWriter, pcm_bytes: bytes):
    """Send PCM audio through AudioSocket with clock-based pacing.

    Splits pcm_bytes into 320-byte frames (20ms each) and sends them
    at real-time pace to avoid buffer overrun at the Asterisk side.
    """
    total_frames = 0
    t_start = time.monotonic()

    offset = 0
    while offset < len(pcm_bytes):
        chunk = pcm_bytes[offset : offset + AUDIOSOCKET_FRAME_BYTES]
        # Pad last frame if needed
        if len(chunk) < AUDIOSOCKET_FRAME_BYTES:
            chunk = chunk + b"\x00" * (AUDIOSOCKET_FRAME_BYTES - len(chunk))

        packet = _make_audio_packet(chunk)
        writer.write(packet)
        total_frames += 1
        offset += AUDIOSOCKET_FRAME_BYTES

        # Clock-based pacing: sleep until next frame is due
        # Always yield to event loop for prompt cancellation handling
        expected_time = t_start + total_frames * AUDIOSOCKET_FRAME_DURATION
        now = time.monotonic()
        delay = expected_time - now
        await asyncio.sleep(max(delay, 0))

    # Flush any remaining buffered data
    try:
        await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass

    audio_duration = total_frames * AUDIOSOCKET_FRAME_DURATION
    elapsed = time.monotonic() - t_start
    logger.info("Audio sent: %d frames (%.1fs audio) in %.1fs", total_frames, audio_duration, elapsed)


async def _transcribe_and_respond(
    pcm_bytes: bytes,
    call_uuid,
    utterance_num: int,
    writer: asyncio.StreamWriter,
    playback_flag: asyncio.Event,
    vad: SileroVAD,
):
    """Transcribe speech, generate response, synthesize TTS, and send audio back."""
    loop = asyncio.get_running_loop()
    call_id = str(call_uuid or "unknown")

    # Step 1: STT
    t0 = time.monotonic()
    text = await loop.run_in_executor(stt_executor, stt_engine.transcribe, pcm_bytes)
    stt_latency = time.monotonic() - t0

    if not text:
        logger.warning("TRANSCRIPTION [%s] #%d: (empty result)", call_id, utterance_num)
        return

    logger.info("TRANSCRIPTION [%s] #%d: %s (stt=%.2fs)", call_id, utterance_num, text, stt_latency)

    # Step 2: Get AI response (with tool calling)
    t1 = time.monotonic()
    response_text = await llm_client.chat(
        text, call_id, tools=openai_tools, tool_executor=mcp_tools.call_tool if mcp_tools else None
    )
    llm_latency = time.monotonic() - t1

    # Step 3: TTS synthesis (in thread pool)
    t2 = time.monotonic()
    tts_pcm = await loop.run_in_executor(tts_executor, tts_engine.synthesize, response_text)
    tts_latency = time.monotonic() - t2

    if not tts_pcm:
        logger.warning("TTS produced no audio for: '%s'", response_text[:80])
        return

    logger.info(
        "RESPONSE [%s] #%d: %s (llm=%.2fs, tts=%.2fs)",
        call_id, utterance_num, response_text[:100], llm_latency, tts_latency,
    )

    # Step 4: Send audio back with playback suppression
    playback_flag.set()
    try:
        await _send_audio(writer, tts_pcm)
    except (ConnectionResetError, BrokenPipeError):
        logger.info("Connection lost during TTS playback")
    except asyncio.CancelledError:
        logger.info("TTS playback cancelled (new utterance)")
        raise
    finally:
        playback_flag.clear()
        # Reset VAD after playback so stale state doesn't cause false triggers
        vad.reset_utterance()


async def handle_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    """Handle a single AudioSocket connection from Asterisk."""
    peer = writer.get_extra_info("peername")
    logger.info("New connection from %s", peer)

    sock = writer.get_extra_info("socket")
    if sock is not None:
        sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1)

    call_uuid = None
    packet_count = 0
    utterance_count = 0
    start_time = time.monotonic()

    # Per-call VAD instance (needs own model for internal state tracking)
    vad = SileroVAD(
        threshold=VAD_THRESHOLD,
        min_silence_ms=VAD_MIN_SILENCE_MS,
        speech_pad_ms=VAD_SPEECH_PAD_MS,
        min_speech_ms=VAD_MIN_SPEECH_MS,
        max_speech_s=VAD_MAX_SPEECH_S,
    )
    vad.load()

    # Audio reframe buffer: AudioSocket sends 320-byte frames,
    # VAD needs 512-byte frames
    reframe_buf = bytearray()

    # Playback flag: when set, incoming audio is consumed but not processed by VAD
    playback_flag = asyncio.Event()

    # Track the active response task (only one TTS response at a time)
    active_response_task: asyncio.Task | None = None

    try:
        while True:
            try:
                header = await asyncio.wait_for(
                    reader.readexactly(HEADER_SIZE), timeout=READ_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.warning("Read timeout (%ds) — closing connection", READ_TIMEOUT)
                break
            except asyncio.IncompleteReadError:
                logger.info("Connection closed by peer (incomplete header)")
                break

            pkt_type = header[0]
            payload_len = struct.unpack(">H", header[1:3])[0]

            if payload_len > MAX_PAYLOAD:
                logger.warning("Payload too large (%d bytes) — dropping connection", payload_len)
                break

            if payload_len > 0:
                try:
                    payload = await asyncio.wait_for(
                        reader.readexactly(payload_len), timeout=READ_TIMEOUT
                    )
                except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                    logger.warning("Failed to read payload (%d bytes)", payload_len)
                    break
            else:
                payload = b""

            if pkt_type == TYPE_HANGUP:
                logger.info("Hangup received")
                # If speaking when hangup, transcribe the remainder (no TTS response)
                if vad.state == VADState.SPEAKING:
                    audio = vad.get_speech_audio()
                    duration_ms = vad.get_speech_duration_ms()
                    if duration_ms >= VAD_MIN_SPEECH_MS:
                        utterance_count += 1
                        logger.info(
                            "Hangup during speech — transcribing remainder (%dms)",
                            duration_ms,
                        )
                        # On hangup, just transcribe (don't try to send TTS back)
                        loop = asyncio.get_running_loop()
                        text = await loop.run_in_executor(
                            stt_executor, stt_engine.transcribe, audio
                        )
                        if text:
                            logger.info(
                                "TRANSCRIPTION [%s] #%d: %s",
                                call_uuid or "unknown",
                                utterance_count,
                                text,
                            )
                break

            elif pkt_type == TYPE_UUID:
                call_uuid = uuid.UUID(bytes=payload)
                logger.info("Call UUID: %s", call_uuid)
                vad.reset()
                llm_client.start_call(str(call_uuid))

                # Send greeting to caller
                loop = asyncio.get_running_loop()
                greeting_pcm = await loop.run_in_executor(
                    tts_executor, tts_engine.synthesize, GREETING_TEXT
                )
                if greeting_pcm:
                    playback_flag.set()
                    try:
                        await _send_audio(writer, greeting_pcm)
                    except (ConnectionResetError, BrokenPipeError):
                        logger.info("Connection lost during greeting")
                    finally:
                        playback_flag.clear()
                        vad.reset_utterance()

            elif pkt_type == TYPE_AUDIO:
                packet_count += 1

                # During TTS playback, consume audio but skip VAD processing
                if playback_flag.is_set():
                    reframe_buf.clear()
                    continue

                # Accumulate into reframe buffer
                reframe_buf.extend(payload)

                # Process complete VAD frames
                while len(reframe_buf) >= VAD_FRAME_BYTES:
                    frame = bytes(reframe_buf[:VAD_FRAME_BYTES])
                    del reframe_buf[:VAD_FRAME_BYTES]

                    state = vad.process_frame(frame)

                    if state == VADState.SPEECH_END:
                        audio = vad.get_speech_audio()
                        duration_ms = vad.get_speech_duration_ms()
                        utterance_count += 1
                        logger.info(
                            "Utterance #%d complete (%dms audio)",
                            utterance_count,
                            duration_ms,
                        )

                        # Cancel any ongoing TTS response before starting a new one
                        if active_response_task and not active_response_task.done():
                            active_response_task.cancel()
                            try:
                                await active_response_task
                            except asyncio.CancelledError:
                                pass
                            playback_flag.clear()

                        active_response_task = asyncio.create_task(
                            _transcribe_and_respond(
                                audio, call_uuid, utterance_count, writer, playback_flag, vad
                            )
                        )
                        vad.reset_utterance()

            elif pkt_type == TYPE_DTMF:
                digit = payload.decode("ascii", errors="replace") if payload else "?"
                logger.info("DTMF: %s", digit)

            elif pkt_type == TYPE_ERROR:
                error_code = payload[0] if payload else 0
                logger.warning("Error packet received: code=0x%02x", error_code)
                break

            else:
                logger.warning("Unknown packet type: 0x%02x", pkt_type)

    except ConnectionResetError:
        logger.info("Connection reset by peer")
    except Exception:
        logger.exception("Unexpected error handling connection")
    finally:
        # Wait for active response task to finish
        if active_response_task and not active_response_task.done():
            active_response_task.cancel()
            try:
                await active_response_task
            except asyncio.CancelledError:
                pass

        # Clean up per-call conversation history
        if call_uuid:
            llm_client.end_call(str(call_uuid))

        duration = time.monotonic() - start_time
        logger.info(
            "Call ended — UUID: %s, packets: %d, utterances: %d, duration: %.1fs",
            call_uuid or "unknown",
            packet_count,
            utterance_count,
            duration,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def main():
    global stt_engine, stt_executor, tts_engine, tts_executor, llm_client, mcp_tools, openai_tools

    # Clear stale readiness flag from previous run
    try:
        os.remove(READY_FLAG)
    except FileNotFoundError:
        pass

    # Initialize tools. Local in-process tools are always available;
    # MCP servers are added on top when their URLs are configured.
    mcp_tools = MCPMulti()
    mcp_tools.add_local(LocalTools())

    mcp_servers = [
        (MCP_SONOFF_URL, "sonoff"),
        (MCP_MIKROTIK_URL, "mikrotik"),
    ]
    for url, name in mcp_servers:
        if not url:
            continue
        try:
            await mcp_tools.add_server(url, api_key=MCP_API_KEY, name=name)
        except Exception as e:
            logger.error("MCP [%s] connection failed: %s", name, e)

    openai_tools = mcp_tools.get_openai_tools()
    logger.info("Tools loaded: %d tools total", len(openai_tools))

    # Fetch device list from MCP for LLM context (saves a list_devices round-trip per call)
    device_context = ""
    try:
        device_context = await mcp_tools.call_tool("list_devices", {})
        logger.info("Device list cached for LLM context (%d chars)", len(device_context))
    except Exception as e:
        logger.warning("Failed to fetch device list for LLM context: %s", e)

    # Initialize LLM client
    if not DEEPSEEK_API_KEY:
        logger.error("DEEPSEEK_API_KEY not set — exiting")
        return
    llm_client = LLMClient(api_key=DEEPSEEK_API_KEY, model=DEEPSEEK_MODEL, device_context=device_context)
    logger.info("LLM client initialized (model=%s)", DEEPSEEK_MODEL)

    # Initialize SaluteSpeech auth if needed
    salute_auth = None
    if "salute" in (STT_ENGINE, TTS_ENGINE):
        if not SALUTE_CLIENT_SECRET:
            logger.error("SALUTE_CLIENT_SECRET not set but salute engine requested — exiting")
            return
        from salute_auth import SaluteSpeechAuth
        salute_auth = SaluteSpeechAuth(SALUTE_CLIENT_SECRET)
        logger.info("SaluteSpeech auth initialized")

    # Initialize STT engine
    logger.info("Initializing STT engine (engine=%s, workers=%d)...", STT_ENGINE, STT_WORKERS)
    if STT_ENGINE == "salute":
        stt_engine = SaluteSpeechSTT(auth=salute_auth)
    else:
        stt_engine = STTEngine(model_name=STT_MODEL)
    stt_engine.load()

    stt_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=STT_WORKERS, thread_name_prefix="stt"
    )

    # Initialize TTS engine
    logger.info("Initializing TTS engine (engine=%s, speaker=%s, workers=%d)...", TTS_ENGINE, TTS_SPEAKER, TTS_WORKERS)
    tts_engine = create_tts_engine(TTS_ENGINE, TTS_SPEAKER, auth=salute_auth)
    tts_engine.load()

    tts_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=TTS_WORKERS, thread_name_prefix="tts"
    )

    # Verify Silero VAD model loads correctly at startup
    logger.info("Verifying Silero VAD model load...")
    test_vad = SileroVAD()
    test_vad.load()
    logger.info("VAD model OK")

    # Start SMS handler if configured (before GOIP monitor so we can pass it)
    sms_handler = None
    if SMS_ENABLED and GOIP_HOST:
        whitelist = {n.strip() for n in SMS_WHITELIST.split(",") if n.strip()} if SMS_WHITELIST else set()
        if not whitelist:
            logger.error("SMS_ENABLED=true but SMS_WHITELIST is empty — SMS disabled for safety")
        else:
            sms_handler = SMSHandler(
                llm_client=llm_client,
                mcp_tools=mcp_tools,
                openai_tools=openai_tools,
                sms_password=GOIP_SMS_PASSWORD,
                whitelist=whitelist,
                port=SMS_PORT,
            )
            await sms_handler.start()
    elif SMS_ENABLED:
        logger.warning("SMS_ENABLED=true but GOIP_HOST not set — SMS disabled")
    else:
        logger.info("SMS handler disabled (SMS_ENABLED != true)")

    # Start GOIP monitor if configured (with SMS handler for keepalive watchdog)
    goip_task = None
    if GOIP_HOST:
        goip_task = asyncio.create_task(monitor_goip(GOIP_HOST, GOIP_USER, GOIP_PASSWORD, sms_handler=sms_handler))
    else:
        logger.info("GOIP_HOST not set — GOIP monitoring disabled")

    server = await asyncio.start_server(handle_connection, HOST, PORT)
    logger.info("AudioSocket server listening on %s:%d", HOST, PORT)

    # Signal readiness for healthcheck
    open(READY_FLAG, "w").close()
    logger.info("Readiness flag created: %s", READY_FLAG)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received")
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    async with server:
        await stop_event.wait()
        logger.info("Shutting down server...")

        # Remove readiness flag
        try:
            os.remove(READY_FLAG)
        except FileNotFoundError:
            pass

        if sms_handler:
            await sms_handler.stop()
        if goip_task:
            goip_task.cancel()
            try:
                await goip_task
            except asyncio.CancelledError:
                pass
        server.close()
        await server.wait_closed()
        stt_executor.shutdown(wait=True)
        tts_executor.shutdown(wait=True)
        await llm_client.close()
        if mcp_tools:
            await mcp_tools.close()
        logger.info("Server stopped")


if __name__ == "__main__":
    asyncio.run(main())
