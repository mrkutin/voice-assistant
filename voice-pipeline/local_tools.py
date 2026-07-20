"""Local in-process tools for the LLM agent (no network, no MCP server)."""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from astral import LocationInfo
from astral.sun import sun

logger = logging.getLogger("local_tools")

# Moscow location and timezone
MOSCOW_TZ = "Europe/Moscow"
MOSCOW_LAT = 55.7558
MOSCOW_LON = 37.6173
_TZ = ZoneInfo(MOSCOW_TZ)

# Russian weekday names indexed by datetime.weekday() (Monday=0 .. Sunday=6)
_WEEKDAYS_RU = [
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
]


class LocalTools:
    """In-process tool provider with the same interface as MCPTools.

    Exposes a single tool `get_time` that reports the current Moscow time
    together with today's sun times (dawn, sunrise, sunset, dusk) computed
    locally via the astral library — no network access required.
    """

    def __init__(self):
        self._city = LocationInfo(
            "Moscow", "Russia", MOSCOW_TZ, MOSCOW_LAT, MOSCOW_LON
        )
        self._openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_time",
                    "description": (
                        "Возвращает текущие дату, время и день недели в Москве, "
                        "а также время рассвета, восхода, заката и сумерек на сегодня, "
                        "и информацию о том, наступил ли уже восход/закат солнца "
                        "(день сейчас или ночь). Вызывай при вопросах о времени или "
                        "командах, привязанных ко времени суток, восходу, закату, дню или ночи."
                    ),
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def get_openai_tools(self) -> list[dict]:
        """Return tools in OpenAI function calling format."""
        return self._openai_tools

    def tool_names(self) -> list[str]:
        """Return list of tool names this provider offers."""
        return ["get_time"]

    async def call_tool(self, name: str, arguments: dict) -> str:
        """Execute a local tool and return the result as text."""
        if name != "get_time":
            return f"Error: unknown tool: {name}"

        try:
            return self._get_time()
        except Exception as e:
            logger.error("get_time failed: %s", e, exc_info=True)
            return f"Ошибка получения времени: {e}"

    def _get_time(self) -> str:
        """Build the human-readable Russian time/sun report."""
        now = datetime.now(_TZ)
        s = sun(self._city.observer, date=now.date(), tzinfo=_TZ)

        dawn = s["dawn"]
        sunrise = s["sunrise"]
        sunset = s["sunset"]
        dusk = s["dusk"]

        weekday = _WEEKDAYS_RU[now.weekday()]
        is_daytime = sunrise <= now <= sunset
        sunrise_occurred = now >= sunrise
        sunset_occurred = now >= sunset

        # Determine sun phase word
        if now < dawn or now >= dusk:
            phase = "ночь"
        elif now < sunrise:
            phase = "рассвет"
        elif now < sunset:
            phase = "день"
        else:
            phase = "закат (сумерки)"

        def hm(dt: datetime) -> str:
            return dt.strftime("%H:%M")

        return (
            f"Сейчас в Москве (MSK, UTC+3): {now.strftime('%d.%m.%Y')}, "
            f"{weekday}, {hm(now)}.\n"
            f"Рассвет начинается: {hm(dawn)}, восход: {hm(sunrise)}, "
            f"закат: {hm(sunset)}, сумерки заканчиваются: {hm(dusk)}.\n"
            f"Сейчас: {phase}. День сейчас: {'да' if is_daytime else 'нет'} "
            f"(ночь: {'нет' if is_daytime else 'да'}).\n"
            f"Восход уже наступил сегодня: {'да' if sunrise_occurred else 'нет'}. "
            f"Закат уже наступил сегодня: {'да' if sunset_occurred else 'нет'}."
        )

    async def close(self):
        """No resources to release — present for interface compatibility."""
        return
