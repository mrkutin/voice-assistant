# Voice Assistant — Setup Guide

## Requirements

- Docker + Docker Compose v2
- Docker network `shared-network` (created by nginx project)
- GOIP-1 GSM gateway on local network
- `.env` file with API keys

## Quick Start

```bash
# Clone
git clone ssh://git@git.it-laboratory.com:2222/mrkutin/voice-assistant.git
cd voice-assistant

# Configure
cp .env.example .env
# Edit .env — set GOIP_SIP_PASSWORD, DEEPSEEK_API_KEY, MCP_API_KEY

# Deploy
docker compose up -d --build

# Verify
docker compose ps          # Both services should be "healthy"
docker compose logs -f     # Watch logs
```

## Environment Variables

### Required (.env)

| Variable | Description |
|----------|-------------|
| `GOIP_SIP_PASSWORD` | SIP auth password for GOIP trunk |
| `DEEPSEEK_API_KEY` | DeepSeek API key for LLM |
| `MCP_API_KEY` | Shared API key for MCP servers (Sonoff, Mikrotik) |

### Optional (docker-compose.yml)

| Variable | Default | Description |
|----------|---------|-------------|
| `STT_ENGINE` | `gigaam` | STT engine: `gigaam` or `salute` |
| `TTS_ENGINE` | `edge` | TTS engine: `silero`, `edge`, or `salute` |
| `TTS_SPEAKER` | `ru-RU-DmitryNeural` | TTS voice |
| `LOG_FORMAT` | `json` | Log format: `json` or `text` |
| `LOG_LEVEL` | `INFO` | Log level |
| `GOIP_HOST` | (empty) | GOIP IP for monitoring (e.g. `10.0.0.44`) |
| `GOIP_USER` | `admin` | GOIP web UI username |
| `GOIP_PASSWORD` | `admin` | GOIP web UI password |
| `SALUTE_CLIENT_SECRET` | (empty) | SaluteSpeech client secret (if using salute engine) |
| `SMS_ENABLED` | `false` | Enable SMS command handling via GOIP |
| `SMS_WHITELIST` | (empty) | Comma-separated phone numbers allowed to send SMS commands |
| `GOIP_SMS_PASSWORD` | (empty) | Password for GOIP SMS UDP protocol |

## GOIP Configuration

1. Open GOIP web UI: `http://10.0.0.44` (admin/admin)
2. **Basic VoIP Settings**:
   - SIP Proxy: `10.0.0.31:5060`
   - SIP Registrar: `10.0.0.31:5060`
   - Auth ID: `goip`
   - Password: same as `GOIP_SIP_PASSWORD` in `.env`
3. **Call Divert**:
   - Forward to VoIP: Enable
   - Forward number: `100`
4. **Caller ID**:
   - CID Forward Mode: Use CID as SIP Caller ID

## SMS Commands (Optional)

SMS commands allow controlling smart home devices via text messages.

### GOIP SMS Server Configuration

1. Open GOIP web UI: `http://10.0.0.44`
2. Go to **Configurations → SMS**
3. **SMS Server**: Enable
4. **SMS Server IP**: voice-pipeline host IP (e.g. `10.0.0.31`)
5. **SMS Server Port**: `44444`
6. **SMS Client ID**: any non-empty value (e.g. `goip1`)
7. **Password**: same as `GOIP_SMS_PASSWORD` in `.env` (must be non-empty — GOIP won't connect without it)
8. Save and reboot GOIP
9. Verify: Status page should show **SMS = Y** (green)

### Enable in .env

```bash
SMS_ENABLED=true
SMS_WHITELIST=+79955001117,+79152427185   # allowed phone numbers (same as voice whitelist)
GOIP_SMS_PASSWORD=your-sms-password        # must match GOIP SMS Server config, non-empty
GOIP_HOST=10.0.0.44                      # required for GOIP HTTP API
```

### How It Works

```
Incoming SMS → GOIP → UDP :44444 → voice-pipeline
  → whitelist check → DeepSeek LLM + MCP tools → action executed
```

- SMS triggers the same LLM + MCP tools pipeline as voice calls (e.g. "Включи бойлер" → device turns on)
- Reply SMS is **not sent** (no outgoing SMS plan on current SIM) — result is logged only
- Whitelisted numbers only; unknown senders are silently ignored (logged as warning)
- Duplicate SMS messages are deduplicated by GOIP message ID

## Verify Deployment

```bash
# Check container health
docker compose ps

# Check GOIP SIP registration
docker exec asterisk asterisk -rx 'pjsip show endpoints'
# Should show "goip" endpoint with contact

# Check voice pipeline
docker exec voice-pipeline python healthcheck.py
echo $?  # Should be 0

# Test with a phone call
# Call the MegaFon number → should hear greeting → speak → hear AI response
```

## Architecture

```
Phone Call → GOIP-1 (GSM→SIP) → Asterisk PBX → AudioSocket → Voice Pipeline
                                                                ├── Silero VAD
                                                                ├── GigaAM STT
                                                                ├── DeepSeek LLM + MCP tools
                                                                └── TTS → audio back to caller
```

## Logs

All call data (transcriptions, LLM responses, latencies) is in structured JSON logs.

| Data | Location | Retention |
|------|----------|-----------|
| Voice pipeline logs | `docker compose logs voice-pipeline` | ~24h (50MB, 5 x 10MB files) |
| Asterisk logs | `docker compose logs asterisk` / volume `asterisk-logs` | ~24h (50MB) |

Search logs by call UUID:
```bash
docker compose logs voice-pipeline | grep "call-uuid-here"
```
