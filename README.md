# Voice Assistant — AI Phone Assistant over GSM

Call a regular phone number, speak a natural-language command, and control your
smart home — or send an SMS to do the same. No app, no smart speaker: any phone
that can dial a number becomes the interface.

The assistant answers the call, transcribes your speech, reasons about intent
with an LLM, calls the right tools to act on your devices, and speaks the result
back to you — all in real time.

## How it works

```
Phone call ─▶ GSM gateway (GSM→SIP) ─▶ Asterisk PBX ─▶ AudioSocket ─▶ Voice Pipeline (Python)
                                                                        ├── Silero VAD    (endpointing)
                                                                        ├── STT           (GigaAM v3 / SaluteSpeech)
                                                                        ├── LLM           (DeepSeek, function calling)
                                                                        │     └── MCP tools (smart-home control)
                                                                        └── TTS           (Edge / Silero / SaluteSpeech)
                                                                              └─▶ audio streamed back to caller

SMS ─────────▶ GSM gateway ─▶ UDP ─▶ Voice Pipeline (whitelist ─▶ LLM + MCP tools ─▶ action)
```

A caller's audio is streamed bidirectionally over Asterisk's **AudioSocket**
protocol as raw PCM. Silero VAD detects when the caller starts and stops
speaking, the STT engine transcribes the utterance, and the text is handed to
the LLM. The LLM interprets the command, calls **MCP tools** to control devices,
and returns a reply that the TTS engine synthesizes and streams back — the caller
hears a spoken answer.

## Stack

| Stage | Primary | Alternatives | Why |
|-------|---------|--------------|-----|
| Telephony | GSM gateway + Asterisk PBX | — | Turns a SIM card into a callable/SMS endpoint |
| VAD | Silero VAD | — | Low-latency, accurate endpointing on CPU |
| STT | GigaAM v3 | SaluteSpeech (cloud) | Strong Russian recognition, trained on 8 kHz call audio |
| LLM | DeepSeek Chat (OpenAI SDK) | — | Function calling drives the MCP tools |
| TTS | Edge TTS | Silero v5, SaluteSpeech | Good quality, configurable voice |
| Actions | MCP servers | — | Smart-home control (e.g. [sonoff-mcp](https://github.com/mrkutin/sonoff-mcp), mikrotik-mcp) |

Everything runs in Docker and is orchestrated with `docker-compose`. Device
control is delegated to standalone **MCP servers**, so adding new capabilities is
a matter of plugging in another tool provider rather than touching the pipeline.

## Components

| Component | Role |
|-----------|------|
| **GSM gateway** | Converts inbound phone calls to SIP and forwards incoming SMS |
| **Asterisk** | SIP PBX; bridges call audio to the pipeline via AudioSocket |
| **Voice Pipeline** (Python) | VAD → STT → LLM → TTS + SMS handler |
| **MCP servers** | Execute device actions requested by the LLM |

## Running

```bash
cp .env.example .env      # fill in DEEPSEEK_API_KEY, MCP_API_KEY, GSM credentials
docker compose up -d
```

Key configuration (see `.env.example` and `docker-compose.yml`):

- `DEEPSEEK_API_KEY` — LLM access
- `STT_ENGINE` / `TTS_ENGINE` — swap speech engines without code changes
- `MCP_*_URL` / `MCP_API_KEY` — endpoints of the MCP tool servers
- `SMS_ENABLED` + `SMS_WHITELIST` — enable SMS commands from trusted numbers

See [`docs/setup.md`](docs/setup.md) for provisioning and
[`docs/runbook.md`](docs/runbook.md) for operations.

## Design notes

- **Protocol-level integration** — audio is handled at the AudioSocket level for
  full control over barge-in, endpointing, and latency, rather than relying on a
  black-box IVR.
- **Pluggable engines** — VAD, STT, TTS, and the tool layer are all swappable via
  environment variables.
- **SMS is fire-and-forget** — inbound SMS commands are executed after a whitelist
  check; no outgoing SMS is sent.
