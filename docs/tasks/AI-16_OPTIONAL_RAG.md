# AI-16. P2: Qdrant + Embeddings + Reranker

**Приоритет:** P2 OPTIONAL  
**Статус при выпуске пакета:** Не начата  
**Зависимости:** G01, baseline AI-15, отдельное решение о необходимости RAG  
**Исполнитель:** AI Backend owner (Codex под ревью человека).  
**Источники:** `docs/contracts/06_MCP_CONTRACTS.md` (P2 `search_docs`, `search_similar_incidents`), `docs/03_AI_DELIVERY_PLAN.md`, decision register

## Зачем и что должно получиться

Добавить **knowledge retrieval**, не подменяя живую диагностику: поиск по runbooks, прошлым RCA и архитектурным документам. Измерить, даёт ли RAG лучший результат, чем текущий LangGraph+MCP baseline.

## Объём работы

1. Определить corpus и privacy/retention: runbooks, docs, approved past RCA; исключить secrets и raw private logs без согласования.
2. Offline индексатор: parsing, chunking с source metadata, версионность документов, dedup, incremental reindex.
3. Сравнить **Qwen3-Embedding-0.6B** и **BGE-M3** на собственном benchmark: recall@k, latency, RAM, mixed RU/EN, exact identifiers. Модели — кандидаты, не утверждение качества.
4. Qdrant collection(s), фильтрация project/environment/access; scopes server-side.
5. Rerank только top-K при реальной пользе: **GTE multilingual reranker**, **BGE-reranker-v2-m3** или **Qwen3-Reranker-0.6B** — сравнить latency/quality и memory footprint.
6. Результаты возвращать структурированными с provenance и permission checks; по согласованию интегрировать tools `search_docs` и `search_similar_incidents` через MCP.
7. Не смешивать live telemetry/metrics/traces с docs vector memory: они остаются в первичных системах.
8. Учитывать resource contention с Qwen 7B на Mac; encoder models запускать отдельным runtime/on demand при необходимости.

## Не входит

RAG как обязательный путь для любого запроса; рекомендация модели без измерений; самовольное включение чужих RCA; пользовательский чат-бот вне scope.

## Acceptance Criteria

1. Воспроизводимый retrieval benchmark и baseline без reranker.
2. Output содержит original document IDs/urls/chunk spans, не fake citations.
3. Access/project filtering проверен.
4. Empty/no permission даёт пустой безопасный ответ.
5. Команда сравнила качество с/без RAG на eval cases и явно решила подключение.
6. MVP G03 остаётся независимым от P2.

## Проверки и негативные сценарии

Offline benchmark: 50+ размеченных query-doc пар по мере доступности корпуса; если корпуса/разметки нет — task blocked, не выдумывать score. Runbook old/new, RU/EN, exact service name, permission leak, long chunk, index drift.

## Результат передачи / выходной контракт

Отдельный P2 модуль, который можно выключить флагом и без него сохранить расследование; реальный выбор embedding/reranker сделан по замерам.

## Правила исполнения

- Перед изменениями: проверить текущее дерево и Git status; прочитать `AGENTS.md`, `README.md` этого каталога и `QUALITY_GATE.md`.
- Сначала реальная проверка предпосылок и краткий план, затем малые изменения с unit/contract tests.
- Не выполнять push/merge автоматически, не утверждать несуществующий API v1, не отчитываться о mock как о live.
- Закрыть Story только после выполнения DoD и отчёта с командами и результатами.

## Локальный прогон

Реализован автономный режим. Встроенный Qdrant хранит индекс на диске.
При включении RAG воркер один раз перед первым решением ищет по тексту
алерта. В `untrusted_knowledge` попадает до двух фрагментов — одна инструкция
и один прошлый RCA. Они помогают выбрать диагностическую проверку.
Только наблюдения инструментов проходят сборку Evidence. Контекст поиска
не добавляется в checkpoints, timeline или callback отдельным полем.
При ошибке или превышении двух секунд воркер продолжает без подсказок.
В логах доступен `rag.lookup` с результатом и временем без текста документов.

В первом терминале запустите отдельный локальный encoder. Первый запуск
загружает GGUF в кэш. Для повторного запуска можно добавить `--offline`.

```sh
llama-server -hf ggml-org/bge-m3-Q8_0-GGUF --alias bge-m3 \
  --embedding --pooling cls --parallel 1 --ctx-size 2048 \
  --host 127.0.0.1 --port 18082 --no-ui
```

Во втором терминале из корня проекта выполните команды ниже. Каталог
должен быть локальным и выделенным под этот демо-набор. Для одного
каталога допускается один процесс Qdrant одновременно.

```sh
curl -fsS http://127.0.0.1:18082/health
export AI_AGENT_RAG_PATH="$HOME/.local/share/ai-agent/rag-demo"
export AI_AGENT_RAG_PROJECT_ID=55555555-5555-4555-8555-555555555555
export AI_AGENT_RAG_ENVIRONMENT_ID=66666666-6666-4666-8666-666666666666
export AI_AGENT_RAG_ACCESS='["docs","incidents"]'
uv run --locked --extra rag python scripts/rag.py sync tests/fixtures/rag/snapshot.json
uv run --locked --extra rag python scripts/rag.py search 'payment-service HTTP 500 spike'
uv run --locked --extra rag python scripts/rag.py search --incidents 'payment-service HTTP 500 spike'
```

Для сравнения расследований запустите также обычный Qwen2.5-Coder
из [README](../../README.md) на порту 8080. Проверьте его готовность.
В отчёте сравните `knowledge_sources`, `mcp_calls` и `evidence_sources`.
Флаг `--rag` включает поиск для оценочного прогона и считает отсутствие
контекста ошибкой на этом наборе. Воркер включает поиск только при
`AI_AGENT_RAG_ENABLED=true`. Последняя команда запускает его с тестовым
MCP и временной PostgreSQL.

```sh
curl -fsS http://127.0.0.1:8080/health
uv run --locked --extra rag python scripts/evaluate_investigations.py --live
uv run --locked --extra rag python scripts/evaluate_investigations.py --live --rag
AI_AGENT_RAG_ENABLED=true uv run --locked --extra rag python scripts/demo_investigation.py --live-code
```

### Снимок и доступ

- [Пример снимка](../../tests/fixtures/rag/snapshot.json) задаёт **полный**
  список источников для одной пары проект и окружение. `sync` удаляет
  пропавшие, отозванные и истёкшие записи в этом срезе. Пустой список
  очищает срез. Повторный запуск пересчитывает только изменённые точки.
  При сбое записи повторите синхронизацию с актуальным полным снимком.
  Операция не атомарна. После удаления источника история его версий
  в индексе не сохраняется.
- Входной JSON формирует доверенный оператор. Допускаются только проверенные
  `runbook`, `architecture` и `rca` с `approved: true`. Для RCA поле `id`
  содержит UUID инцидента. В `body` передаётся текст или Markdown,
  в `path` — относительный путь. Опционально задаются исходная HTTPS-ссылка
  `url` и `expires_at` в UTC. Срок проверяется и при чтении.
  Диапазон `[start, end)` измеряется в символах исходного текста.
  Фрагменты до 480 символов перекрываются на 48 символов.
- Исключите персональные данные, секреты и сырую телеметрию до импорта.
  Автоматическая проверка ловит лишь распространённые форматы.
  Тексты хранятся в payload локального индекса. Доступ к каталогу и снимку
  должен быть ограничен. После истечения срока запустите `sync` для очистки.
- Без явного `AI_AGENT_RAG_ACCESS` выдача пустая. В демо права одинаковы
  для всех расследований заданного проекта и окружения. Документы без
  service_ids доступны всем сервисам в этой области. Пользовательские ACL
  проверяет владелец источника. Локальные обработчики
  `search_docs` и `search_similar_incidents` проверены по схемам каталога MCP.
  Публикация инструментов на общем MCP-сервере остаётся на согласовании.

### AI-27. Получение разборов при запуске расследования

Для автоматического обновления запустите воркер с зависимостями `--extra rag`,
локальным encoder и выделенным `AI_AGENT_RAG_PATH`. Укажите
`AI_AGENT_RAG_ENABLED=true`, `AI_AGENT_RAG_SOURCE=backend`,
`AI_AGENT_RAG_ACCESS='["incidents"]'`, адреса `AI_AGENT_AUTH_URL`,
`AI_AGENT_INCIDENTS_URL` и передайте `AI_AGENT_AUTH_CLIENT_SECRET` через
хранилище секретов. Если заданы `AI_AGENT_RAG_PROJECT_ID` или
`AI_AGENT_RAG_ENVIRONMENT_ID`, они ограничивают доступ и в этом режиме.
Ручной `sync` не нужен. Режимы `local` и `mcp` остаются отдельными.

Перед первым решением и при восстановлении воркер получает полный снимок.
Ниже приведён проект HTTP-контракта для согласования с бэкендом.
На стороне AI он проверен с имитацией HTTP.

1. `POST /internal/v1/oauth/token` с Basic для `ai-backend`,
   `grant_type=client_credentials`, `audience=incidents` и
   `scope=incidents.rag.read` возвращает `access_token`.
2. `GET /internal/v1/projects/{project_id}/reviewed-incidents?environment_id=…`
   с Bearer возвращает разрешённые записи в `{"items": [], "next_cursor": null}`.
   Непустой курсор передаётся как `cursor`. До 100 записей на страницу,
   до 20 страниц и 4 МиБ за весь снимок.
3. Нужна одна последняя версия на инцидент, стабильная между страницами.
   Пример записи находится в массиве `reviews` [фикстуры](../../tests/fixtures/rag/reviews.json).
   При каждом изменении увеличивайте `version`. Для `confirmed` нужен
   `root_cause`, для `corrected` — `corrected_root_cause`. При отзыве
   передайте `rejected` либо исключите запись из полного снимка.

В Qdrant попадают только записи с общим сервисом, за исключением текущего
инцидента и расследования. При смене набора сервисов кэш для проекта и
окружения заменяется. Отклонённые записи исчезают при следующем успешном
получении снимка. При ошибке загрузки старый кэш остаётся на диске,
но воркер продолжает без подсказки из этого источника. Разбор помогает
выбрать проверку и не становится Evidence текущего инцидента.

Проверка без бэкенда и живой модели —
`uv run --locked --extra rag pytest -q tests/integration/rag`.

### Сравнение поиска

[Разметка](../../tests/fixtures/rag/queries.json) содержит 60 синтетических
русских и английских запросов с одним ожидаемым документом на каждый.
Поиск оценивается по 12 инструкциям, без порога сходства и без RCA.
Для своего набора передайте `--dataset` с каталогом из двух файлов
`snapshot.json` и `queries.json`. Для дополнительных моделей запустите
каждый сервер в отдельном терминале.

```sh
llama-server -hf Qwen/Qwen3-Embedding-0.6B-GGUF:Q8_0 --alias qwen3-embedding \
  --embedding --pooling last --parallel 1 --ctx-size 2048 \
  --host 127.0.0.1 --port 18081 --no-ui

llama-server -hf gpustack/bge-reranker-v2-m3-GGUF:Q8_0 --alias bge-reranker \
  --reranking --parallel 1 --ctx-size 2048 \
  --host 127.0.0.1 --port 18083 --no-ui
```

```sh
uv run --locked --extra rag python scripts/evaluate_rag.py --model bge-m3 --port 18082
uv run --locked --extra rag python scripts/evaluate_rag.py --model bge-m3 --port 18082 --rerank
uv run --locked --extra rag python scripts/evaluate_rag.py --model qwen3-embedding --port 18081
uv run --locked --extra rag python scripts/evaluate_rag.py --model qwen3-embedding --port 18081 --rerank
```

Замер 11.12.2026 на Apple M2 Pro, 16 ГБ, llama.cpp build 11669, GGUF Q8_0,
контекст 2048, встроенный Qdrant в памяти. Повторный последовательный прогон,
по 60 запросов на вариант, без одновременной генерации. Время включает
эмбеддинг запроса, поиск и при наличии пересортировку первых пяти фрагментов.

| Модель | Recall@1 | Recall@3 | p50, мс | p95, мс |
|---|---:|---:|---:|---:|
| Qwen3-Embedding-0.6B | 49/60 | 59/60 | 16,83 | 22,54 |
| Qwen3 + BGE-reranker-v2-m3 | 58/60 | 60/60 | 146,73 | 156,64 |
| BGE-M3 | 57/60 | 60/60 | 17,63 | 19,73 |
| BGE-M3 + BGE-reranker-v2-m3 | 58/60 | 60/60 | 145,69 | 154,24 |

RSS процессов по `ps` сразу после соответствующих прогонов составил примерно
864 МиБ для Qwen3, 365 МиБ для BGE-M3 и 369 МиБ для reranker.
Это разовые значения без оценки пика и полной памяти Metal.

Для демо выбран BGE-M3. Воркер применяет `AI_AGENT_RAG_MIN_SCORE=0.6`,
подобранный на примерах AI-15. Reranker по умолчанию выключен. Для включения
задайте `AI_AGENT_RAG_RERANK=true`. Для смены encoder укажите
`AI_AGENT_RAG_MODEL=qwen3-embedding`, `AI_AGENT_RAG_PORT=18081` и повторите
`sync`. При замене весов под тем же именем создайте индекс в новом каталоге.

На шести синтетических кейсах AI-15 с живой Qwen2.5-Coder-7B Q4_K_M
(8192 токена, JSON Schema) обе конфигурации прошли 6/6 проверок за один
прогон каждой. В режиме RAG все шесть получили подходящую инструкцию,
только платёжный кейс получил прошлый RCA. Итог в обоих режимах —
`inconclusive` по условиям кейсов. Улучшение качества расследований на
реальных инцидентах пока не установлено. Для решения о включении на общем
стенде нужны разрешённый корпус, независимая разметка и согласование команды.
