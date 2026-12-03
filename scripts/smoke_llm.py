import asyncio
import sys

import httpx

from ai_agent.application.services.llm_probe import (
    configured_model_is_listed,
    run_llm_probe,
)
from ai_agent.core.config import Settings
from ai_agent.llm.errors import LLMError
from ai_agent.llm.providers.llama_cpp import LlamaCppProvider

PROMPT = (
    "В payment-service наблюдаются HTTP 500 и PostgreSQL connection timeout. "
    "Какие данные нужно проверить для расследования? Используй только данное "
    "описание; не утверждай, что видел реальные логи, метрики или трассировки."
)


async def main() -> int:
    settings = Settings()
    try:
        if not await configured_model_is_listed(settings):
            print("Настроенная модель не найдена в /v1/models.", file=sys.stderr)
            return 1

        answer = await run_llm_probe(PROMPT, LlamaCppProvider(settings))
    except (httpx.HTTPError, LLMError, ValueError, KeyError, TypeError) as exc:
        print(
            f"Локальный llama-server недоступен или ответ некорректен: "
            f"{type(exc).__name__}",
            file=sys.stderr,
        )
        return 1

    print("Ответ локальной модели (без доступа к диагностическим данным):")
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
