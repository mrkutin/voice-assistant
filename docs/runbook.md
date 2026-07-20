# Voice Assistant — Runbook

## Common Issues

### GOIP offline / no GSM registration

**Symptoms**: Calls don't come through, GOIP web UI shows GSM Status != "LOGIN"

**Steps**:
1. Check GOIP web UI: `http://10.0.0.44`
2. Check GSM signal level (CSQ > 10 is ok, < 5 is bad)
3. Check SIM card: SIM Status should be "READY"
4. If SIM shows error, power cycle GOIP:
   ```bash
   # From server (same LAN)
   curl -u admin:admin "http://10.0.0.44/default/en_US/reboot.html"
   ```
5. If signal is consistently low — try repositioning GOIP antenna
6. MegaFon SIM required (Tele2 doesn't work — weak 2G coverage)

### Voice pipeline crash / not responding

**Symptoms**: Calls connect to Asterisk but no audio response

**Steps**:
1. Check container status:
   ```bash
   docker compose ps
   ```
2. Check logs:
   ```bash
   docker compose logs --tail=50 voice-pipeline
   ```
3. Common causes:
   - Out of memory (STT/TTS models are large) — check `docker stats`
   - API key expired/invalid — check DEEPSEEK_API_KEY
   - MCP server unreachable — check sonoff-mcp/mikrotik-mcp containers
4. Restart:
   ```bash
   docker compose restart voice-pipeline
   # Wait for healthcheck to pass (up to 120s for model loading)
   docker compose ps
   ```
5. After voice-pipeline recreate, restart Asterisk for DNS refresh:
   ```bash
   docker compose restart asterisk
   ```

### Asterisk not routing calls

**Symptoms**: GOIP registered but calls don't reach voice pipeline

**Steps**:
1. Check GOIP SIP registration:
   ```bash
   docker exec asterisk asterisk -rx 'pjsip show endpoints'
   ```
   Should show `goip` endpoint with a Contact address
2. Check dialplan:
   ```bash
   docker exec asterisk asterisk -rx 'dialplan show from-goip'
   ```
3. Check active channels during a call:
   ```bash
   docker exec asterisk asterisk -rx 'core show channels'
   ```
4. Check Asterisk logs:
   ```bash
   docker compose logs --tail=100 asterisk
   ```
5. If GOIP not registered: check SIP password matches between `.env` and GOIP web UI

### No audio / one-way audio

**Symptoms**: Call connects, might hear greeting, but one or both directions silent

**Steps**:
1. Check AudioSocket connection in voice-pipeline logs — should see "New connection" and "Call UUID"
2. Check if TTS produces audio — look for "Audio sent: N frames" in logs
3. Verify RTP ports are open:
   ```bash
   docker exec asterisk asterisk -rx 'rtp show channels'
   ```
4. Check voice-pipeline healthcheck:
   ```bash
   docker exec voice-pipeline python healthcheck.py
   ```
5. If greeting plays but responses don't — likely STT/LLM issue, check those logs

### STT not recognizing speech

**Symptoms**: Calls work but transcriptions are empty or garbage

**Steps**:
1. Check VAD is detecting speech — look for "Utterance #N complete" in logs
2. If no utterances detected:
   - Check VAD_THRESHOLD (lower = more sensitive, default 0.5)
   - Check VAD_MIN_SPEECH_MS (default 250ms)
3. If utterances detected but transcription empty:
   - Check STT engine logs for errors
   - For GigaAM: ensure model loaded correctly at startup
   - For SaluteSpeech: check SALUTE_CLIENT_SECRET validity
4. Check audio duration — very short utterances (< 250ms) are discarded

### LLM not responding / slow

**Symptoms**: Speech transcribed but no TTS response, or very long delay

**Steps**:
1. Check DeepSeek API key: `DEEPSEEK_API_KEY` in `.env`
2. Check logs for LLM errors or timeouts
3. Check if MCP tool calls are hanging:
   ```bash
   docker compose logs --tail=50 voice-pipeline | grep -i "tool\|mcp"
   ```
4. Check MCP servers:
   ```bash
   docker ps | grep -E "sonoff-mcp|mikrotik-mcp"
   ```
5. If MCP servers are down, LLM will still respond (just can't execute tools)

### SMS not working

**Symptoms**: Send SMS to GOIP number but command is not executed

**Steps**:
1. Check `SMS_ENABLED=true` in `.env` and container has the env var:
   ```bash
   docker exec voice-pipeline env | grep SMS
   ```
2. Check voice-pipeline logs for SMS messages:
   ```bash
   docker compose logs voice-pipeline | grep -i sms
   ```
3. If no "SMS received" in logs — check GOIP SMS connection:
   - GOIP Status page: SMS column should show **Y** (green)
   - If **N**: GOIP web UI → Configurations → SMS → verify:
     - SMS Server: Enable
     - SMS Server IP: `10.0.0.31`, Port: `44444`
     - SMS Client ID: non-empty (e.g. `goip1`)
     - Password: non-empty, matches `GOIP_SMS_PASSWORD` in `.env`
   - After changing settings: reboot GOIP
4. If "SMS from non-whitelisted number" — add the number to `SMS_WHITELIST` in `.env`
5. If "SMS received" but no "SMS result" — check LLM/MCP errors in logs
6. Check UDP port is exposed:
   ```bash
   docker compose ps  # should show 44444/udp mapping
   ```
7. Note: reply SMS is **not sent** (no outgoing SMS plan) — check logs for "SMS result" to see LLM response

## Maintenance

### View recent calls in logs
```bash
# Last 10 call summaries
docker compose logs voice-pipeline | grep "Call ended"

# All log entries for a specific call
docker compose logs voice-pipeline | grep "<CALL-UUID>"

# Recent transcriptions with latencies
docker compose logs voice-pipeline | grep "TRANSCRIPTION"

# Recent AI responses with latencies
docker compose logs voice-pipeline | grep "RESPONSE"
```

### Full restart
```bash
docker compose down
docker compose up -d --build
# Wait for healthcheck (~2 min for model loading)
docker compose ps
```
