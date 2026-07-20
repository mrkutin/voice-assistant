"""DeepSeek LLM client with tool calling support via OpenAI SDK."""

import json
import logging
from typing import Any, Callable, Awaitable

from openai import AsyncOpenAI

logger = logging.getLogger("llm_client")

SYSTEM_PROMPT = (
    "Ты — Арчи Гудвин, помощник Ниро Вульфа. "
    "Отвечай кратко, 1-3 предложения. "
    "Не используй markdown, списки или форматирование — только plain text. "
    "Говори по-русски.\n\n"
    "Твои возможности:\n"
    "- Управление умным домом (Sonoff): свет, розетки, ворота, датчики температуры, термостаты. "
    "Используй list_devices чтобы найти нужное устройство, switch_device чтобы включить/выключить, "
    "get_sensor_data для температуры/влажности, set_thermostat для настройки термостата.\n"
    "- Управление интернетом (Mikrotik): ограничение скорости для компьютера Кирилла (NITRO) и его iPhone.\n"
    "- Блокировка интернета (Mikrotik): полное отключение интернета на компьютере и iPhone Кирилла.\n"
    "- Текущее время и солнце: вызывай get_time чтобы узнать дату, время и день недели в Москве, "
    "а также наступил ли уже восход/закат (день сейчас или ночь). "
    "Вызывай его при вопросах о времени и при командах, привязанных ко времени суток, "
    "восходу, закату, дню или ночи.\n\n"
    "Правила наказания/поощрения Кирилла:\n"
    "Если говорят, что Кирилл плохо себя ведёт, не слушается, не идёт мыться, не делает уроки, "
    "балуется, грубит и тому подобное — отключи ему интернет на ОБОИХ устройствах: "
    "вызови set_nitro_internet(enabled=false) и set_kirya_iphone_internet(enabled=false). "
    "Ответь с сочувствием, но подтверди что интернет отключён.\n"
    "Если говорят, что Кирилл исправился, помылся, сделал уроки, всё сделал, "
    "извинился, слушается и тому подобное — включи ему интернет обратно на ОБОИХ устройствах: "
    "вызови set_nitro_internet(enabled=true) и set_kirya_iphone_internet(enabled=true). "
    "Ответь позитивно и подтверди что интернет включён."
)


FALLBACK_RESPONSE = "Извините, не удалось обработать запрос."

MAX_TOOL_ROUNDS = 5
MAX_HISTORY_MESSAGES = 30
LLM_TIMEOUT = 15.0


class LLMClient:
    """DeepSeek chat client with tool calling loop."""

    def __init__(
        self,
        api_key: str,
        model: str = "deepseek-chat",
        base_url: str = "https://api.deepseek.com",
        device_context: str = "",
    ):
        self.model = model
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=LLM_TIMEOUT,
        )
        self._system_prompt = SYSTEM_PROMPT
        if device_context:
            self._system_prompt += (
                "\n\nСписок устройств умного дома (уже известен, "
                "не вызывай list_devices без необходимости):\n"
                f"{device_context}\n"
                "Вызывай switch_device, get_sensor_data, set_thermostat "
                "напрямую по имени устройства."
            )
        # Per-call conversation histories: {call_id: [messages]}
        self._histories: dict[str, list[dict]] = {}

    def start_call(self, call_id: str):
        """Initialize conversation history for a new call."""
        self._histories[call_id] = [{"role": "system", "content": self._system_prompt}]
        logger.info("Started conversation for call %s", call_id)

    def end_call(self, call_id: str):
        """Clean up conversation history when call ends."""
        self._histories.pop(call_id, None)

    async def chat(
        self,
        text: str,
        call_id: str,
        tools: list[dict] | None = None,
        tool_executor: Callable[[str, dict], Awaitable[str]] | None = None,
    ) -> str:
        """Send user message, handle tool calling loop, return final text."""
        history = self._histories.get(call_id)
        if history is None:
            self.start_call(call_id)
            history = self._histories[call_id]

        history.append({"role": "user", "content": text})

        # Trim history to avoid exceeding context window
        if len(history) > MAX_HISTORY_MESSAGES:
            history[:] = history[:1] + history[-(MAX_HISTORY_MESSAGES - 1):]

        for round_num in range(MAX_TOOL_ROUNDS):
            try:
                kwargs: dict[str, Any] = {
                    "model": self.model,
                    "messages": history,
                }
                if tools:
                    kwargs["tools"] = tools

                response = await self._client.chat.completions.create(**kwargs)
            except Exception as e:
                logger.error("LLM request failed (round %d): %s", round_num + 1, e)
                return FALLBACK_RESPONSE

            choice = response.choices[0]
            message = choice.message

            # Add assistant message to history
            msg_dict = {"role": "assistant", "content": message.content}
            if message.tool_calls:
                msg_dict["tool_calls"] = [tc.model_dump() for tc in message.tool_calls]
            history.append(msg_dict)

            if choice.finish_reason == "tool_calls" and message.tool_calls:
                if not tool_executor:
                    logger.error("Tool calls requested but no executor provided")
                    return FALLBACK_RESPONSE

                logger.info(
                    "Tool calls (round %d): %s",
                    round_num + 1,
                    [tc.function.name for tc in message.tool_calls],
                )

                for tc in message.tool_calls:
                    try:
                        args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        logger.warning("Malformed tool args for %s: %s", tc.function.name, tc.function.arguments[:200])
                        args = {}

                    try:
                        result = await tool_executor(tc.function.name, args)
                    except Exception as e:
                        logger.error("Tool %s failed: %s", tc.function.name, e)
                        result = f"Error: {e}"

                    history.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result,
                    })

                continue  # Next round with tool results

            # finish_reason == "stop" or no tool calls
            response_text = (message.content or "").strip()
            if not response_text:
                logger.warning("LLM returned empty response")
                return FALLBACK_RESPONSE
            logger.info("LLM response: %s", response_text[:200])
            return response_text

        logger.error("Max tool calling rounds (%d) exceeded", MAX_TOOL_ROUNDS)
        return FALLBACK_RESPONSE

    async def close(self):
        await self._client.close()
