"""SaluteSpeech OAuth token manager.

Obtains and caches access tokens for SaluteSpeech STT/TTS APIs.
Token TTL is 30 minutes; refreshed when less than 60 seconds remain.
"""

import asyncio
import logging
import time
import uuid

import httpx

logger = logging.getLogger("salute_auth")

OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
TOKEN_TTL = 1800  # 30 minutes
REFRESH_MARGIN = 60  # refresh when < 60s left


class SaluteSpeechAuth:
    def __init__(self, client_secret: str):
        self._client_secret = client_secret  # already base64-encoded
        self._token: str | None = None
        self._expires_at: float = 0
        self._lock = asyncio.Lock()

    async def get_token(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._expires_at - REFRESH_MARGIN:
                return self._token
            return await self._refresh_token()

    async def _refresh_token(self) -> str:
        rq_uid = str(uuid.uuid4())
        logger.info("Requesting new SaluteSpeech token (RqUID=%s)", rq_uid)

        async with httpx.AsyncClient(verify=False, timeout=10) as client:
            resp = await client.post(
                OAUTH_URL,
                headers={
                    "Authorization": f"Basic {self._client_secret}",
                    "RqUID": rq_uid,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data="scope=SALUTE_SPEECH_PERS",
            )
            resp.raise_for_status()

        data = resp.json()
        self._token = data["access_token"]
        # Use server-provided expiry if available, otherwise default TTL
        expires_at = data.get("expires_at")
        if expires_at:
            self._expires_at = int(expires_at) / 1000  # ms → seconds
        else:
            self._expires_at = time.time() + TOKEN_TTL

        logger.info("SaluteSpeech token obtained, expires in %.0fs",
                     self._expires_at - time.time())
        return self._token
