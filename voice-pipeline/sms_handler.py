"""SMS handler — receive SMS via GOIP UDP protocol, process with LLM + MCP tools."""

import asyncio
import logging
import time

logger = logging.getLogger("sms_handler")


class SMSHandler:
    """Receive incoming SMS from GOIP via UDP, process with LLM + MCP tools."""

    def __init__(
        self,
        llm_client,
        mcp_tools,
        openai_tools: list[dict],
        sms_password: str,
        whitelist: set[str],
        port: int = 44444,
    ):
        self._llm = llm_client
        self._mcp = mcp_tools
        self._tools = openai_tools
        self._sms_password = sms_password
        self._whitelist = whitelist
        self._port = port
        self._transport: asyncio.DatagramTransport | None = None
        self._seen_ids: set[str] = set()
        self.last_keepalive: float | None = None

    async def start(self):
        """Start UDP server for GOIP SMS protocol."""
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _SMSProtocol(self),
            local_addr=("0.0.0.0", self._port),
        )
        logger.info("SMS handler listening on UDP :%d", self._port)

    async def stop(self):
        if self._transport:
            self._transport.close()
            self._transport = None
            logger.info("SMS handler stopped")

    async def handle_message(self, data: bytes, addr: tuple):
        """Parse and handle an incoming UDP message from GOIP."""
        try:
            text = data.decode("utf-8", errors="replace").strip()
        except Exception:
            logger.warning("Failed to decode UDP packet from %s", addr)
            return

        fields = _parse_goip_message(text)
        if not fields:
            logger.debug("Unparseable UDP message from %s: %s", addr, text[:200])
            return

        # Determine message type by prefix
        msg_type = fields.get("_type", "")

        if msg_type == "req":
            # Keepalive — respond with reg:ID;status:200;
            req_id = fields.get("req", "")
            ack = f"reg:{req_id};status:200;\n"
            if self._transport:
                self._transport.sendto(ack.encode("utf-8"), addr)
            self.last_keepalive = time.monotonic()
            logger.debug("SMS keepalive from %s (id=%s)", addr, req_id)

        elif msg_type == "RECEIVE":
            req_id = fields.get("RECEIVE", "")
            # ACK immediately so GOIP doesn't retry
            ack = f"RECEIVE {req_id} OK\n"
            if self._transport:
                self._transport.sendto(ack.encode("utf-8"), addr)

            # Validate password
            password = fields.get("password", "")
            if self._sms_password and password != self._sms_password:
                logger.warning("SMS password mismatch from %s — ignored", addr)
                return

            srcnum = fields.get("srcnum", "")
            msg = fields.get("msg", "")
            logger.info("SMS received from %s: %s", srcnum, msg[:200])

            # Deduplicate (GOIP may retry before receiving ACK)
            if req_id in self._seen_ids:
                logger.debug("SMS duplicate id=%s — skipped", req_id)
                return
            self._seen_ids.add(req_id)
            # Keep set bounded
            if len(self._seen_ids) > 1000:
                self._seen_ids.clear()

            # Whitelist check
            if not self._is_allowed(srcnum):
                logger.warning("SMS from non-whitelisted number %s — ignored", srcnum)
                return

            # Process with LLM
            task = asyncio.create_task(self._process_sms(srcnum, msg, req_id))
            task.add_done_callback(self._on_task_done)

        else:
            logger.debug("Unknown SMS message type from %s: %s", addr, text[:200])

    @staticmethod
    def _on_task_done(task: asyncio.Task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("SMS processing task failed: %s", exc, exc_info=exc)

    def _is_allowed(self, number: str) -> bool:
        if not self._whitelist:
            return False
        # Normalize: strip spaces, compare with and without +
        normalized = number.strip().replace(" ", "")
        if normalized in self._whitelist:
            return True
        if normalized.startswith("+") and normalized[1:] in self._whitelist:
            return True
        if "+" + normalized in self._whitelist:
            return True
        return False

    async def _process_sms(self, sender: str, text: str, sms_id: str):
        """Process SMS command with LLM + MCP tools."""
        call_id = f"sms-{sms_id}"
        try:
            self._llm.start_call(call_id)
            response = await self._llm.chat(
                text, call_id,
                tools=self._tools,
                tool_executor=self._mcp.call_tool if self._mcp else None,
            )
        except Exception:
            logger.exception("LLM processing failed for SMS from %s", sender)
            response = "Ошибка обработки запроса."
        finally:
            self._llm.end_call(call_id)

        logger.info("SMS result for %s: %s", sender, response)


class _SMSProtocol(asyncio.DatagramProtocol):
    """asyncio datagram protocol that delegates to SMSHandler."""

    def __init__(self, handler: SMSHandler):
        self._handler = handler

    def datagram_received(self, data: bytes, addr: tuple):
        asyncio.ensure_future(self._handler.handle_message(data, addr))

    def error_received(self, exc: Exception):
        logger.error("UDP error: %s", exc)


def _parse_goip_message(text: str) -> dict[str, str] | None:
    """Parse GOIP 'key:value;key:value;' format.

    The first field determines message type (e.g. 'req:123' or 'RECEIVE:456').
    It is stored both under its key and as '_type'.
    The 'msg' field is treated specially — everything after 'msg:' until end
    is taken as its value (may contain semicolons and colons).
    """
    if ":" not in text:
        return None

    # Handle 'msg' field specially — it may contain ; and :
    msg_marker = ";msg:"
    msg_idx = text.find(msg_marker)
    if msg_idx != -1:
        parseable = text[:msg_idx]
        msg_value = text[msg_idx + len(msg_marker) :].rstrip(";\n\r ")
    else:
        parseable = text
        msg_value = None

    fields = {}
    first_key = None
    for part in parseable.split(";"):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            continue
        key, _, value = part.partition(":")
        key = key.strip()
        value = value.strip()
        if first_key is None:
            first_key = key
        fields[key] = value

    if msg_value is not None:
        fields["msg"] = msg_value

    if first_key:
        fields["_type"] = first_key
    return fields if fields else None
