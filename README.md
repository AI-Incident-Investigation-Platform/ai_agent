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

## Демо из терминала

Сценарии используют FastAPI с тестовой авторизацией, настоящий воркер,
LangGraph, локальный MCP Streamable HTTP и PostgreSQL. MCP отдаёт синтетические
логи, метрики и снимок кода. `--completed` использует детерминированную
демо-модель. `--live-code` запускает тот же инцидент с локальной Qwen.
`--live` показывает отдельный случай, где одного лога недостаточно.

### 1. Подготовка

```sh
uv sync --locked
export AI_AGENT_LOG_LEVEL=INFO
AI_DEMO_DIR=$(mktemp -d /tmp/ai-demo.XXXXXX)
set -o pipefail
```

По умолчанию каждый сценарий использует временную PostgreSQL. Для
`--keep` укажите отдельную локальную базу и существующую схему через
`AI_AGENT_CHECKPOINT_DSN` и `AI_AGENT_CHECKPOINT_SCHEMA`. Для уже
созданной локальной базы на Mac:

```sh
AI_PG_HOME="$HOME/.local/share/ai-agent"
AI_PG_DIR="$AI_PG_HOME/postgres"
if ! pg_ctl -D "$AI_PG_DIR" status >/dev/null 2>&1; then
  pg_ctl -D "$AI_PG_DIR" -l "$AI_PG_HOME/postgres.log" \
    -o "-h 127.0.0.1 -p 55432 -k $AI_PG_DIR" -w start
fi
export AI_AGENT_CHECKPOINT_DSN="host=$AI_PG_DIR port=55432 dbname=ai_agent user=ai_demo"
export AI_AGENT_CHECKPOINT_SCHEMA=ai_checkpoints
```

Для настройки новой базы см. «Запуск API и воркера» ниже.

### 2. Расследование HTTP 500 в payment-service

```sh
uv run --locked python scripts/demo_investigation.py --completed \
  2>&1 | tee "$AI_DEMO_DIR/completed.log"
```

Добавьте `--keep`, если хотите открыть результат в DataGrip.

1. Алерт сообщает о всплеске HTTP 500 на `POST /payments`.
2. Лог Loki показывает, что запрос упал на получении соединения
   в `payments/repository.py:39`, и даёт хеш развёрнутого коммита.
3. Два запроса к Prometheus показывают рост HTTP 5xx с 0 до 18 в секунду
   и заполнение пула с 4 до 20 занятых соединений из 20.
4. `github_get_file` читает локальный снимок кода на этом коммите. На строке
   42 ранний возврат при повторе платежа пропускает `pool.release(conn)`.
5. `GET /result` читает из PostgreSQL отчёт с причиной, четырьмя Evidence,
   рекомендацией по освобождению соединения и проверкой для разработчика.

В демо журнал дополнительно содержит синтетическое событие о невозвращённом
соединении с указанием строки и SHA. Штатный воркер сверяет событие с деревом
синтаксиса Python, лимитом пула и ростом HTTP 5xx. Код из MCP не исполняется.
GitHub-адрес в отчёте синтетический. Если снимок недоступен или версия не
совпадает, в этом сценарии получается `inconclusive`.

### AI-32. От HTTP 500 до строки в коде

Запустите llama-server с Qwen и окном 8192 токена на слот. Для временной базы
понадобятся утилиты PostgreSQL. Из корня проекта выполните

```sh
AI_AGENT_LLM_CONTEXT_TOKENS=8192 AI_AGENT_LOG_LEVEL=WARNING \
  uv run --locked python scripts/demo_investigation.py --stack
```

Два запуска получают один учебный алерт. Локальный MCP возвращает журнал,
трассу, метрики и файлы тестового репозитория. В обоих отчётах ожидается
`completed` с цепочкой `src/api.ts:3 → src/invoice.ts:3 → src/rates.ts:3`.
В первом запуске доступен `github_compare_commits`. В отчёте видно, что строка
с `throw new MissingRateError` добавлена между ревизиями. Во втором запуске
инструмент отключён. Место исключения остаётся в отчёте, связь с релизом
остаётся открытым вопросом.

Вне демо в `AI_AGENT_DEPLOYED_SOURCE` можно добавить `previous_ref` с полным
SHA предыдущей версии того же репозитория. Агент получает пару ревизий из
настроек воркера. Для подтверждения строки нужна ссылка GitHub с
`source_id` вида `owner/repo/<SHA>/src/rates.ts#L3` и полный файл на этой
ревизии. Подробнее в [AI-32](docs/tasks/AI-32_ADVANCED_CODE_INVESTIGATION.md).

### AI-31. Алерт о росте 5xx

При работающей Qwen с окном 8192 на слот запустите

```sh
AI_AGENT_LLM_CONTEXT_TOKENS=8192 AI_AGENT_LOG_LEVEL=WARNING \
  uv run --locked python scripts/demo_investigation.py --grafana
```

Учебная сводка алерта Grafana поступает в Start без указания причины.
В пяти расследованиях модель выбирает инструменты локального MCP. В трёх случаях код или имя ошибки генерируется при запуске, в четвёртом источники противоречат друг другу, в пятом проверяется Redis. Воркер проверяет три источника
и сохраняет RCA во временной PostgreSQL. [Сценарий и ограничения](docs/tasks/AI-31_UNIVERSAL_EVIDENCE_VERIFICATION.md).

### AI-28. Код и конфигурация проекта

Вне демо задайте `AI_AGENT_DEPLOYED_SOURCE` в окружении воркера. Область привязана к
`project_id`, `environment_id` и одному `service_id`. Пример для локального каталога:

```bash
export AI_AGENT_DEPLOYED_SOURCE='{"project_id":"55555555-5555-4555-8555-555555555555","environment_id":"66666666-6666-4666-8666-666666666666","service_id":"77777777-7777-4777-8777-777777777777","workspace":"/absolute/path/to/payments"}'
```

- При наличии `workspace` первый диагностический шаг проверяет локальные файлы,
  если остаётся бюджет ещё на один шаг и вызов. Для повторной проверки можно выбрать
  отдельный путь. Воркеры по-прежнему используют MCP для телеметрии.
- Для GitHub укажите `repository` в формате `owner/repo` и `ref` с полным SHA релиза.
  Их можно использовать вместе с `workspace` или отдельно. Без поля `path` агент может
  искать символы через `github_search_code` и читать файлы по относительному пути
  через `github_get_file`. Доступ определяется подключением MCP. Результаты поиска
  служат подсказками. Содержимое файла проверяется по репозиторию, SHA и пути.
  При ошибке запуска из-за отсутствующей настройки агент дополнительно запрашивает
  `.env.example` и `.env`, если хватает бюджета. Не добавляйте секреты в Git ради проверки.
- Поля `path` и `related_paths` сохраняют прежний режим с фиксированными путями GitHub.
  После смены версии обновите SHA.

Локальное сканирование ограничено 1500 файлами, 1500 каталогами, примерно 8 МиБ за шаг
и 128 КиБ на файл. Ссылки, бинарные файлы и служебные каталоги пропускаются.
Для GitHub обрабатываются полные текстовые ответы до 100 000 байт.
Проверка ищет имена переменных окружения в Python, JS/TS, C#, Go, Java, Rust
и подстановки в конфигурации. Из `.env` извлекаются только имена ключей
в верхнем регистре и признаки пустых значений. Значения не передаются модели.
Импорты Python и JS/TS дают возможные пути для следующей проверки.
Отличия локальной конфигурации не доказывают причину сбоя на сервере.

Демонстрация с временными файлами, тестовой моделью и имитацией MCP:

```sh
uv run --locked python -m pytest -q -s tests/integration/agent/test_repository_inspection.py
```

Ожидается подтверждённая ошибка запуска релиза v12 из-за отсутствия `DB_HOST`.
В рекомендации появятся `Startup.cs`, `.env.example` и `src/config.ts`.
Причина подтверждается логом, реестром релизов и метрикой доступности.

Для прогона с живой Qwen запустите llama-server с окном 8192 на порту 8080.
Затем выполните из корня проекта

```sh
AI_AGENT_LLM_CONTEXT_TOKENS=8192 AI_AGENT_LOG_LEVEL=WARNING \
  uv run --locked python scripts/demo_investigation.py --repository
```

Сценарий использует временную PostgreSQL и локальный MCP по Streamable HTTP.
Логи, метрики, реестр релизов и репозиторий учебные. Проверку локального
каталога и запросы файлов окружения инициирует код агента. Qwen выбирает
дальнейшие действия по JSON Schema. Поиск показывает только первый результат,
`src/index.ts`. Проверка требует перехода в `src/config.ts`, трёх источников
Evidence и статуса `completed`. При неудаче команда завершится с ошибкой.

### Пересмотр гипотезы с Qwen

При работающем llama-server запустите в корне проекта

```sh
uv run --locked python scripts/demo_investigation.py --replan
```

Для сервера на порту 18080 задайте `AI_AGENT_LLM_BASE_URL=http://127.0.0.1:18080/v1`.
Демо использует синтетические данные заказов, временную PostgreSQL и локальный MCP.
В алерте есть исходный файл и подсказки для проверки метрик. В терминале видны
отклонённая гипотеза, следующий вопрос и итоговый RCA. Модель выбирает порядок
действий. Если данных окажется недостаточно, расследование вернёт `inconclusive`,
а проверка демонстрационного сценария завершится с ошибкой.

Для переходов между файлами в `AI_AGENT_DEPLOYED_SOURCE` можно задать
`related_paths` со списком до 15 дополнительных путей из той же версии.
Поддерживаемый случай описан в [AI-20](docs/tasks/AI-20_ADAPTIVE_INVESTIGATION_AND_REPLANNING.md).

### 3. Сценарий с живой Qwen

В отдельном терминале запустите `llama-server`:

```sh
llama-server -hf 'Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M' \
  --jinja --flash-attn on --ctx-size 8192 --host 127.0.0.1 --port 8080 --no-ui
```

В терминале проекта проверьте готовность модели и запустите расследование:

```sh
curl -fsS http://127.0.0.1:8080/health
curl -fsS http://127.0.0.1:8080/v1/models | jq -r '.data[].id'
export AI_AGENT_LLM_BASE_URL=http://127.0.0.1:8080/v1
export AI_AGENT_LLM_MODEL='Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M'
uv run --locked python scripts/demo_investigation.py --live-code \
  2>&1 | tee "$AI_DEMO_DIR/live-code.log"
uv run --locked python scripts/demo_investigation.py --live \
  2>&1 | tee "$AI_DEMO_DIR/live.log"
```

В `--live-code` Qwen выбирает инструменты и аргументы в режиме `json_schema`,
а затем формирует рекомендации по собранным данным. Для показа с
фиксированным порядком и текстом используйте `--completed`. В `--live`
доступна одна строка Loki для проверки `inconclusive`. Для отдельной
проверки нативных вызовов см. [результаты AI-02](docs/tasks/AI-02_RESULT.md).

### 4. Расследование с проверкой нескольких файлов

```sh
AI_AGENT_LOG_LEVEL=WARNING uv run --locked python scripts/demo_multi_file.py
```

Для запуска нужна локальная Qwen. Добавьте `--replay`, чтобы повторить те
же действия без llama-server, или `--keep`, чтобы сохранить результат в
настроенной PostgreSQL. Скрипт использует отдельный сценарий и снимок
репозитория из [тестовых файлов](tests/fixtures/payment_timeout_repo/payments).

- Лог Elasticsearch указывает на HTTP 500 в `payments/api/router.py`.
- Метрики Prometheus показывают рост HTTP 5xx и свободные соединения в пуле.
- Первый файл объясняет, где таймаут превращается в HTTP 500. После проверки
  обработчика агент может идти по вызовам, пока не найдёт, где задан таймаут.
- При наличии всех источников RCA показывает строку конфигурации, где
  250 мс ошибочно превращаются в 0,25 мс. Если файл конфигурации недоступен,
  исход расследования — `inconclusive` с уже собранными доказательствами.

Данные, снимок коммита и адреса Kibana, Grafana и GitHub синтетические.
Терминал показывает, какие данные относятся к каждому источнику.

#### Стенд с Grafana и реальными HTTP-запросами

При запущенных Docker и llama-server:

```sh
AI_AGENT_LOG_LEVEL=WARNING uv run --locked python scripts/demo_multi_file.py --compose
```

Для показа без llama-server добавьте `--replay`. Стенд поднимает
тестовый FastAPI-сервис payments, Prometheus, Loki и Grafana. Grafana доступна
на `http://127.0.0.1:13000/d/payment-demo/payment-service`. Скрипт также
печатает ссылку с фильтром текущего прогона и точным временным диапазоном.

Драйвер отправляет по 18 запросов в секунду. Первые 10 секунд payments
возвращает HTTP 200, затем включает ветку с ошибкой преобразования
таймаута и начинает отдавать HTTP 500. Prometheus собирает счётчики
и переводит `PaymentHTTP500` в `firing`. Скрипт считывает этот алерт,
забирает метрики из Prometheus и лог из Loki и передаёт их в расследование
через локальный MCP. API работает по HTTP, пул соединений имитируется
внутри демо-сервиса.

Стенд остаётся запущенным для просмотра после RCA. Остановить его можно
через `docker compose -f tests/fixtures/payment_timeout_repo/docker.compose.yaml stop`.

### 5. Логи, DataGrip и тесты

В каждом прогоне Start печатает `investigation_id`. По этому ID можно
связать шаги с полученным RCA. Для краткого просмотра событий:

```sh
jq -Rr 'fromjson? | objects | select(.investigation_id != null) |
  [.message, (.tool_name // "-"), (.outcome // "-"), (.duration_ms // "-")] | @tsv' \
  "$AI_DEMO_DIR/completed.log" "$AI_DEMO_DIR/live-code.log" "$AI_DEMO_DIR/live.log"
```

Последний столбец — длительность в миллисекундах. Для показа на одном
экране `AI_AGENT_LOG_LEVEL=WARNING` оставит шаги демо, фрагмент кода и RCA.
С `AI_AGENT_LOG_LEVEL=DEBUG` при повторном прогоне будут видны узлы графа и
операции с checkpoints. В DataGrip откройте `ai_checkpoints.ai_runs` и
разверните `result`, чтобы увидеть RCA и Evidence. `--keep` создаёт новый
ID при каждом запуске. Для просмотра исходящих событий используйте
`ai_checkpoints.ai_callback_outbox` и фильтр по этому ID в `run_id`.

Короткое демо отмены, перезапуска и повторной доставки запускается командой
`uv run --locked python scripts/demo_investigation.py`. Полный набор —
`uv run --locked python scripts/demo_investigation.py --full`.
Эти два режима используют временные базы.

## Локальный RAG

[Запуск, формат снимка и замеры AI-16](docs/tasks/AI-16_OPTIONAL_RAG.md#локальный-прогон).
Для демо доступны 12 синтетических инструкций и один учебный RCA.
По умолчанию поиск отключён. Воркеру без RAG не нужны Qdrant и модель эмбеддингов.

### Демо RAG через MCP

Откройте три терминала в корне проекта. Запустите Qwen в первом.

```bash
llama-server -hf Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M --jinja \
  --flash-attn on --parallel 1 --ctx-size 8192 --host 127.0.0.1 --port 18080 --no-ui
```

Во втором запустите BGE-M3 для эмбеддингов.

```bash
llama-server -hf ggml-org/bge-m3-Q8_0-GGUF --alias bge-m3 --embedding \
  --pooling cls --parallel 1 --ctx-size 2048 --host 127.0.0.1 --port 18082 --no-ui
```

В третьем терминале задайте размер окна одного слота llama.cpp. При лимите 8192
и ответе до 512 токенов на вход остаётся 7680. Параметр необязательный.
Он включает подсчёт через `/apply-template` и `/tokenize` перед генерацией.
Если запрос выбора действия слишком большой, агент один раз сокращает историю,
убирает подсказки RAG и выдержки, сохраняет область, ID и сводки Evidence.
При повторном превышении расследование получает `inconclusive` с причиной
`context_limit`. В логах `llm.request` доступны `prompt_tokens` и `context_compacted`.

Дождитесь загрузки обеих моделей и запустите расследование в третьем.

```bash
AI_AGENT_LLM_CONTEXT_TOKENS=8192 \
AI_AGENT_LLM_BASE_URL=http://127.0.0.1:18080/v1 AI_AGENT_LOG_LEVEL=WARNING \
  uv run --locked --extra rag python scripts/demo_investigation.py --rag
```

Скрипт индексирует учебный снимок во временном Qdrant и запускает локальный MCP.
Сначала агент собирает текущие факты. После нового наблюдения модель может
выбрать `search_docs` или `search_similar_incidents`, если неясно, что проверять
дальше. При очевидном следующем шаге расследование может обойтись без поиска.
За одно расследование каждый источник можно запросить один раз. Между поисками
нужен новый диагностический результат. Агент оставляет бюджет на проверку
версии и отбрасывает совпадения по ID или нормализованному тексту.

Прошлый RCA позволяет предложить версию. Подтвердить её можно только данными
текущего инцидента. Если после лога с алертом 5xx модель пытается завершить
поиск без метрик, агент предлагает проверить `http_5xx_rate`. При повторном
завершении он может сам запросить доступную проверку в пределах бюджета.

Для сравнения режимов на одних и тех же алертах используйте
[парный прогон AI-34](docs/tasks/AI-34_REAL_WORLD_EVALUATION.md#парная-проверка).
В этом прогоне Qwen самостоятельно выбирает инструменты.

В демо после лога модель получает просьбу уточнить поиск по документации.
Запрос она формулирует сама. Для сравнения замените `--rag` на `--live-code`.
Сравните `worker_seconds`, `mcp_calls` и `root_cause` в выводе обоих запусков.
Для подтверждения причины в демо нужны текущие метрики, лог и код.
Все данные инцидента синтетические. Результат читается из PostgreSQL.

Для отдельного воркера укажите `AI_AGENT_RAG_ENABLED=true`, `AI_AGENT_RAG_SOURCE=mcp`
и `AI_AGENT_RAG_ACCESS='["docs","incidents"]'` вместе с настройками MCP.
Сервер должен привязать инструменты к доверенному контексту расследования
и проверить права на источники. В демо эта привязка действует только для одного запуска.

### Память инцидентов между запусками

При работающей BGE-M3 на порту 18082 выполните команды в одном терминале.
Используйте отдельный каталог. **Каждый sync заменяет полный снимок проекта
и окружения**, включая документы. Отсутствующие записи удаляются.

```bash
export AI_AGENT_RAG_PATH="$(mktemp -d)"
export AI_AGENT_RAG_PROJECT_ID=55555555-5555-4555-8555-555555555555
export AI_AGENT_RAG_ENVIRONMENT_ID=66666666-6666-4666-8666-666666666666
export AI_AGENT_RAG_ACCESS='["incidents"]'
uv run --locked --extra rag python scripts/rag.py sync tests/fixtures/rag/reviews.json
uv run --locked --extra rag python scripts/rag.py search 'payment-service HTTP 500 spike' \
  --incidents --service-id 77777777-7777-4777-8777-777777777777
```

Ожидается один результат `incident_memory`. Для следующих запусков сохраните
путь к индексу. При поиске из CLI можно исключить текущий инцидент флагом
`--exclude-incident UUID`. Воркер делает это автоматически. В снимке `reviews`
принимаются решения `confirmed`, `corrected` и `rejected`. Для исправления
нужно указать `corrected_root_cause` и увеличить версию. Отклонённые причины
в поиск не попадают. Сервис сам не записывает в память неподтверждённый RCA.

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
  процесс упал во время расследования, воркер продолжит тот же запуск
  с первого незавершённого узла LangGraph. Сохраняются исходный дедлайн,
  счётчики и собранные доказательства. Если контрольной точки ещё нет,
  воркер начнёт с исходного запроса. При отмене или истечении времени
  диагностика не возобновляется. Вызов, результат которого не успел
  сохраниться, может повториться. Временные подсказки RAG через MCP
  не сохраняются и повторно при восстановлении не загружаются.
- **Доставка.** Callback повторяется с прежним `event_id` и порядковым
  номером. Финальный результат хранится независимо от доставки и доступен
  через внутренний `GET /internal/v1/investigations/{id}/result`.
- **Сбои.** При `503` на `/ready` проверьте DSN, схему и миграции.
  Для LLM проверьте `/v1/models`, для MCP — URL, токен и доступные read-only
  инструменты. Фильтруйте JSON-логи по `investigation_id`; уровень
  `AI_AGENT_LOG_LEVEL=DEBUG` включает время узлов графа и checkpoints.

Диагностика использует `get_incident_context`, `search_logs`,
`query_prometheus` с разрешённым `query_id`, `get_trace` и `get_recent_deployments`
для одного сервиса. Python ограничивает
scope, время и объём вызовов. Закрытие инцидента и эксплуатационные изменения
выполняются на стороне основного бэкенда и команды.

## Проверки

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python scripts/demo_investigation.py --full
uv run --locked python scripts/evaluate_investigations.py --repetitions 3
uv run --locked python scripts/evaluate_investigations.py --live
uv run --locked python scripts/evaluate_investigations.py --live --case misleading-rca
```

`--full` включает контрактные и интеграционные тесты на временной PostgreSQL,
live-тесты модели запускаются явно. `evaluate_investigations.py --live`
проверяет выбор инструментов живой моделью на синтетической телеметрии.
Набор включает 18 сценариев. Семь требуют подтверждённой причины, остальные
проверяют, что агент оставит причину открытой при нехватке данных.
В `redis-verified`, `sql-verified` и `api-verified` агент сверяет лог и
операцию Tempo по сервису и `trace_id`. Время конца операции должно отличаться
от времени лога максимум на секунду. Для SQL проверяется SELECT от одной секунды.
В `release-verified` версия в ошибке запуска должна совпасть с неудачной
выкладкой за предыдущие пять минут, а `service_up` — упасть с 1 до 0.
Для всех четырёх случаев интервал между двумя последними точками метрики
должен включать событие, последняя точка — не позднее минуты после него.
Это локальные правила проверки. Для структурированных журналов AI-31 учитывает типы исключений и коды ошибок.
Поддерживаемые поля и названия операций нужно сверить с реальными источниками.

В `misleading-rca` прошлый отчёт передаётся как синтетическая подсказка без поиска.
Входные данные лежат в `tests/fixtures/investigation_cases.json`, критерии оценки
в `tests/fixtures/investigation_expectations.json`. Отчёт показывает число ложных
подтверждений (`false_confirmations`), пропусков (`misses`), время и число вызовов
имитации MCP. Неверная причина вместо ожидаемой считается обеими ошибками.
Совместная приёмка с `incidents` и источниками команды проводится отдельно.

[Карта проекта](docs/00_START_HERE.md) · [План задач](docs/tasks/README.md) ·
[Контракты](docs/contracts/00_README.md) · [Эксплуатационные логи](docs/tasks/AI-14_OBSERVABILITY_AND_AUDIT.md)
