# AI-15. Демо-инциденты, regression evals и baseline качества

**Приоритет:** P0/P1  
**Статус при выпуске пакета:** Не начата  
**Зависимости:** AI-08 и AI-09; полноценный сервисный E2E после G02  
**Исполнитель:** AI Backend owner (Codex под ревью человека).  
**Источники:** `docs/03_AI_DELIVERY_PLAN.md`, `docs/01_PROJECT_BRIEF.md`, `docs/contracts/03_DOMAIN_MODELS.md`

## Зачем и что должно получиться

Сформировать измеримый тестовый набор расследований по известным неисправностям e-commerce. Оценивать не красоту ответа, а **правильность инструментов, evidence grounding, честное inconclusive, устойчивость и время**.

## Объём работы

1. Согласовать с Infra 6 сценариев: PostgreSQL pool exhaustion, bad deployment, latency cascade, OOM/restarts, RabbitMQ consumer lag, DragonflyDB outage. Здесь RabbitMQ **является диагностируемой системой**, не транспортом AI Backend.
2. Для каждого кейса: конфигурация среды, точная ground truth root cause, симптомы, time window, источники/IDs, expected Evidence, допустимый итог.
3. Два набора: deterministic fixture eval (без серверов) и optional live smoke с настоящими sources/model.
4. Измерять schema validity, evidence precision/unsupported claims, correct incident root cause, tool selection, invalid tool calls, time-to-diagnosis, limit violations, inconclusive calibration.
5. Сохранить результаты и environment provenance: commit, seed, model GGUF, llama.cpp build, hardware, repeated runs sample count.
6. Не выдавать 1 успешный прогон за доказанную accuracy. Добавить regression suite для prompt/tool changes.
7. В eval failures выводить примеры, какие claims/links не подтвердились.

## Не входит

Production fixes, выдуманные «реальные» логи, тесты против чужих сред без разрешения, обязательный RAG до baseline.

## Acceptance Criteria

1. Есть воспроизводимые fixture datasets с известной ground truth.
2. Запуск eval CLI выдаёт машинно-читаемые outcomes.
3. Unsupported Evidence пойман evaluator.
4. Отчёт отделяет offline/mock от live.
5. Нет устойчиво незавершённых run или превышения budget.
6. Минимум один inconclusive test case.

## Проверки и негативные сценарии

Повторные прогон fake/real Qwen по fixed cases, malformed partial data, contradictory source, tool failure, timeout, wrong root cause. Evals не требуют полного инфраструктурного стенда по умолчанию.

## Результат передачи / выходной контракт

Baseline отчёт для защиты проекта; основа решения, имеет ли смысл AI-16 RAG и AI-17 классификатор.

## Локальный baseline

В наборе шесть синтетических инцидентов. Для каждого задан ожидаемый
инструмент, ID источника при наличии телеметрии и причина по условиям
кейса. Ожидаемый итог — `inconclusive`: пять кейсов дают по одному
наблюдению, а в случае DragonflyDB наблюдений нет. Известная причина
хранится в данных оценки и не передаётся живой модели.

```sh
uv run python scripts/evaluate_investigations.py --repetitions 3
uv run python scripts/evaluate_investigations.py --live
uv run python scripts/evaluate_investigations.py --live --case postgres-pool-exhaustion
```

Для первого прогона достаточно зависимостей проекта. `--live` подключает
совместимый с JSON Schema `llama-server` и использует те же синтетические
ответы инструментов. Скрипт печатает отчёт в JSON и возвращает код 1,
если хотя бы один кейс не прошёл. В отчёте видны вызовы инструментов,
источники Evidence, исход, длительность и причины провалов.

Детерминированный прогон проверяет граф, бюджеты и привязку RCA к источникам.
Прогон с моделью также проверяет, как она выбирает инструмент и
`query_id` по описанию инцидента с диагностической подсказкой.
Оценка точности установленной первопричины потребует кейсов
с несколькими независимыми источниками. Для проверки протокола MCP и
сохранения результата в PostgreSQL используйте отдельное демо
`uv run python scripts/demo_investigation.py --live`.

Первый замер на базе `e49d622` с локальными изменениями AI-15.
Детерминированный прогон — 18 из 18. Qwen2.5-Coder-7B-Instruct Q4_K_M,
`llama.cpp` b11669, Apple M2 Pro, контекст 8192, температура 0 —
6 из 6 за одну серию. Длительность одного расследования составила
от 4,94 до 18,59 секунды. В кейсе DragonflyDB отчёт корректно остался
без Evidence. Совместный прогон с бэкендом и источниками команды
предстоит провести отдельно.

## Правила исполнения

- Перед изменениями: проверить текущее дерево и Git status; прочитать `AGENTS.md`, `README.md` этого каталога и `QUALITY_GATE.md`.
- Сначала реальная проверка предпосылок и краткий план, затем малые изменения с unit/contract tests.
- Не выполнять push/merge автоматически, не утверждать несуществующий API v1, не отчитываться о mock как о live.
- Закрыть Story только после выполнения DoD и отчёта с командами и результатами.
