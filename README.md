# AI Incident Investigator — AI Backend

Один агент LangGraph расследует инциденты с помощью локальной LLM и read-only
инструментов MCP. Воркер сохраняет checkpoints, Evidence, итоговый RCA и очередь
callback-событий в PostgreSQL. Основной бэкенд владеет инцидентами, авторизацией
пользователей и передачей прогресса во фронтенд. Контракты проекта имеют статус
**v0.2-draft**.

## Быстрый запуск без основного бэкенда

Нужны Python 3.14, [uv](https://docs.astral.sh/uv/) и PostgreSQL с командами
`initdb` и `pg_ctl` в `PATH`. Выполните из корня проекта:

```sh
uv sync --locked
uv run --locked python scripts/demo_investigation.py
```

Демо поднимает временную PostgreSQL на локальном Unix-сокете и показывает
приём и повтор запроса, отмену, Evidence после прерывания воркера и повторы
доставки. Модель, MCP и получатель callbacks в этом прогоне тестовые.

### Демо с локальной Qwen

В отдельном терминале запустите `llama-server`:

```sh
llama-server -hf 'Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M' \
  --jinja --flash-attn on --ctx-size 8192 --host 127.0.0.1 --port 8080
```

Затем запустите расследование:

```sh
uv run --locked python scripts/demo_investigation.py --live
```

Скрипт проверяет наличие модели в `/v1/models`, поднимает временную PostgreSQL
и настоящий локальный MCP Streamable HTTP на синтетических данных. Живая Qwen
выбирает действие, воркер сохраняет Evidence и связанный RCA. Для единственного
лога ожидается `inconclusive`: наблюдение подтверждает симптом, причина требует
дополнительных данных.

Для этой модели используйте `AI_AGENT_LLM_ACTION_MODE=json_schema` в настройках
воркера. Агент получает типизированное решение, добавляет область расследования
из запроса и валидирует аргументы перед MCP. Демо само выбирает этот режим.
Режим `native` ожидает структурированное поле `tool_calls`. Результаты замера
этого режима для Qwen описаны в [AI-02](docs/tasks/AI-02_RESULT.md).

## Запуск API и воркера

Для локальной конфигурации используйте [.env.example](.env.example). Для
постоянного локального запуска подготовьте отдельную схему на запущенном
PostgreSQL. Например, для новой локальной базы:

```sh
createdb ai_agent
psql -d ai_agent -v ON_ERROR_STOP=1 -c 'CREATE SCHEMA ai_checkpoints'
export AI_AGENT_CHECKPOINT_DSN='dbname=ai_agent'
export AI_AGENT_CHECKPOINT_SCHEMA=ai_checkpoints
```

Для расследований также задайте
`AI_AGENT_MCP_URL` и при необходимости `AI_AGENT_MCP_TOKEN` через окружение.
Адрес модели задаётся `AI_AGENT_LLM_BASE_URL` (включая `/v1`), а
`AI_AGENT_LLM_MODEL` должен совпадать с ID из `/v1/models`.

```sh
uv run --locked python -m ai_agent.worker migrate
```

Запустите процессы в двух терминалах с одной конфигурацией:

```sh
uv run --locked uvicorn ai_agent.api.app:app --host 127.0.0.1 --port 8000 --no-access-log
uv run --locked python -m ai_agent.worker run
```

`GET /health` проверяет, что API отвечает. `GET /ready` проверяет подключение
к PostgreSQL и наличие таблиц реестра, outbox и checkpoints. Проверка
доступности модели и MCP выполняется отдельно через live-демо.

Внутренние REST-операции используют служебную авторизацию через
`AI_AGENT_AUTH_URL`. Для самостоятельной проверки используйте демо.
Исходящие callbacks включаются через `AI_AGENT_INCIDENTS_URL`; для них
нужны `AI_AGENT_AUTH_URL` и `AI_AGENT_AUTH_CLIENT_SECRET`.
Передавайте токены и пароль PostgreSQL через локальное окружение или
хранилище секретов.

## Операции и диагностика

- **Start.** Повтор запроса с прежним `investigation_id`, тем же
  `Idempotency-Key` и тем же телом возвращает уже зарегистрированный запуск.
  При занятом воркере API возвращает `429` с `Retry-After`.
- **Cancel и Retry.** Отмена кооперативная. Уже собранное Evidence может
  сохраниться. Повтор расследования после терминального исхода запускается
  с новым `investigation_id` и ключом идемпотентности.
- **Перезапуск.** Поднимите воркер с теми же PostgreSQL и схемой. Если
  расследование было прервано, воркер учитывает последний checkpoint и
  сохраняет доступное Evidence. Потерянный исполнитель может дать итог
  `failed` с частичными данными.
- **Доставка.** Callback повторяется с прежним `event_id` и порядковым
  номером. Финальный результат хранится независимо от доставки и доступен
  через внутренний `GET /internal/v1/investigations/{id}/result`.
- **Сбои.** При `503` на `/ready` проверьте DSN, схему и миграции.
  Для LLM проверьте `/v1/models`, для MCP — URL, токен и доступные read-only
  инструменты. Фильтруйте JSON-логи по `investigation_id`; уровень
  `AI_AGENT_LOG_LEVEL=DEBUG` включает время узлов графа и checkpoints.

Диагностика использует `get_incident_context`, `search_logs`,
`query_prometheus` с разрешённым `query_id` и `get_trace`. Python ограничивает
scope, время и объём вызовов. Закрытие инцидента и эксплуатационные изменения
выполняются на стороне основного бэкенда и команды.

## Проверки

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python scripts/demo_investigation.py --full
uv run --locked python scripts/evaluate_investigations.py --repetitions 3
uv run --locked python scripts/evaluate_investigations.py --live
```

`--full` включает контрактные и интеграционные тесты на временной PostgreSQL,
live-тесты модели запускаются явно. `evaluate_investigations.py --live`
проверяет выбор инструментов живой моделью на синтетической телеметрии.
Совместная приёмка с `incidents` и источниками команды проводится отдельно.

[Карта проекта](docs/00_START_HERE.md) · [План задач](docs/tasks/README.md) ·
[Контракты](docs/contracts/00_README.md) · [Эксплуатационные логи](docs/tasks/AI-14_OBSERVABILITY_AND_AUDIT.md)
