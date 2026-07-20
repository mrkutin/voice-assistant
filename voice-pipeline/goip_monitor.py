"""GOIP GSM gateway monitor.

Periodically checks GOIP status page via HTTP and logs GSM registration
status and signal level. Runs as an asyncio background task.
"""

import asyncio
import logging
import re
import time
from urllib.request import Request, urlopen
from base64 import b64encode

logger = logging.getLogger("goip_monitor")

CHECK_INTERVAL = 60  # seconds
SMS_KEEPALIVE_TIMEOUT = 300  # 5 minutes without keepalive = hung
REBOOT_COOLDOWN = 600  # 10 minutes between reboots


def _fetch_status(host: str, user: str, password: str) -> str:
    """Fetch GOIP status page (blocking HTTP call)."""
    url = f"http://{host}/default/en_US/status.html"
    credentials = b64encode(f"{user}:{password}".encode()).decode()
    req = Request(url, headers={"Authorization": f"Basic {credentials}"})
    with urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _parse_status(html: str) -> dict:
    """Extract GSM status and signal level from GOIP status page."""
    info = {}

    # GSM status: look for "GSM Status" or "GSM" field
    gsm_match = re.search(r"GSM\s*(?:Status)?\s*[:=]\s*(\w+)", html, re.IGNORECASE)
    if gsm_match:
        info["gsm_status"] = gsm_match.group(1)

    # Signal level (RSSI or CSQ)
    signal_match = re.search(r"(?:Signal|RSSI|CSQ)\s*[:=]\s*(\d+)", html, re.IGNORECASE)
    if signal_match:
        info["signal"] = int(signal_match.group(1))

    # SIM status
    sim_match = re.search(r"SIM\s*(?:Status)?\s*[:=]\s*(\w+)", html, re.IGNORECASE)
    if sim_match:
        info["sim_status"] = sim_match.group(1)

    # VoIP registration
    voip_match = re.search(r"(?:VoIP|SIP)\s*(?:Status|Reg)?\s*[:=]\s*(\w+)", html, re.IGNORECASE)
    if voip_match:
        info["voip_status"] = voip_match.group(1)

    return info


def _reboot_goip(host: str, user: str, password: str):
    """Reboot GOIP via HTTP API (blocking call)."""
    url = f"http://{host}/default/en_US/reboot.html"
    credentials = b64encode(f"{user}:{password}".encode()).decode()
    req = Request(url, headers={"Authorization": f"Basic {credentials}"})
    with urlopen(req, timeout=10) as resp:
        resp.read()


async def monitor_goip(host: str, user: str, password: str, sms_handler=None):
    """Background task: periodically check GOIP status and log warnings.

    If sms_handler is provided, monitors SMS keepalive and reboots GOIP
    when the SMS UDP client hangs (known firmware bug).
    """
    logger.info("GOIP monitor started (host=%s, interval=%ds)", host, CHECK_INTERVAL)
    loop = asyncio.get_running_loop()
    last_reboot: float = 0

    while True:
        try:
            html = await loop.run_in_executor(None, _fetch_status, host, user, password)
            status = _parse_status(html)

            if not status:
                logger.warning("GOIP [%s]: could not parse status page", host)
            else:
                gsm = status.get("gsm_status", "unknown")
                signal = status.get("signal")
                voip = status.get("voip_status", "unknown")

                if gsm.lower() not in ("login", "registered", "idle", "y"):
                    logger.warning("GOIP [%s]: GSM not registered (status=%s)", host, gsm)
                elif signal is not None and signal < 10:
                    logger.warning("GOIP [%s]: weak signal (CSQ=%d)", host, signal)
                else:
                    signal_str = f", signal={signal}" if signal is not None else ""
                    logger.debug("GOIP [%s]: gsm=%s, voip=%s%s", host, gsm, voip, signal_str)

        except Exception as e:
            logger.warning("GOIP [%s]: check failed: %s", host, e)

        # Check SMS keepalive watchdog
        if sms_handler and sms_handler.last_keepalive is not None:
            silence = time.monotonic() - sms_handler.last_keepalive
            if silence > SMS_KEEPALIVE_TIMEOUT:
                since_reboot = time.monotonic() - last_reboot
                if since_reboot > REBOOT_COOLDOWN:
                    logger.warning(
                        "GOIP [%s]: no SMS keepalive for %ds — rebooting",
                        host, int(silence),
                    )
                    try:
                        await loop.run_in_executor(None, _reboot_goip, host, user, password)
                        last_reboot = time.monotonic()
                        sms_handler.last_keepalive = time.monotonic()
                        logger.info("GOIP [%s]: reboot triggered, cooldown %ds", host, REBOOT_COOLDOWN)
                    except Exception as e:
                        logger.error("GOIP [%s]: reboot failed: %s", host, e)

        await asyncio.sleep(CHECK_INTERVAL)
