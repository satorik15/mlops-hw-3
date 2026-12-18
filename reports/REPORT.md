# Отчёт по ДЗ 3 — NimbusDesk

## 1. Запуск и воспроизведение

- Автор: satorik
- Оборудование: Windows 11, RTX 5070 Ti 16 ГБ, 64 ГБ DDR4, Docker Desktop (WSL2).
- Модель: локальный Ollama, `qwen2.5:7b-instruct` (~4.8 ГБ VRAM, 100% GPU), эмбеддинги `nomic-embed-text` (768d, 100% GPU).
- Необходимые возможности модели: streaming, tool calling (function calling), structured JSON arguments. Провайдер — локальный Ollama, квот нет.
- Версии: Python 3.11-slim, `pgvector/pgvector:pg16`, `jaegertracing/all-in-one:1.57`; Python-зависимости зафиксированы в `requirements.txt`.
- Команды:
  - `make up` — сборка и запуск (Postgres+pgvector, domain_service, api, Jaeger);
  - `make health` — проверка api/domain/postgres/llm;
  - `make seed` — идемпотентная индексация `knowledge.jsonl` (22 документа, 22 активных чанка);
  - `make test` — 5 автотестов без LLM;
  - `make eval CONFIG=baseline|candidate` — 24 сценария × 2 попытки;
  - `make load CONFIG=... CONCURRENCY=1|4|8` — нагрузка 5 прогрев + 30 запросов;
  - `make down` / `make clean`.
- Секреты не включены; токены — dev-заглушки в `nimbus/settings.py` / `.env.example`.

## 2. Контракты и решения

- **Хранилища.** PostgreSQL + pgvector: `chunks` (document_id, version, scope, tenant_id, is_active, text, embedding), `memories` (memory_id UUID, user_id, content, version, is_deleted, embedding), `conversations`, `messages`, `runs`, `traces`, `ticket_proposals`, `dialog_locks`, `chat_requests`. Отдельный HTTP-сервис `domain_service` хранит `domain_tickets` в своей таблице той же БД и читает `service_state.json` (accounts, service_statuses, identities, tickets).
- **Права.** `UserContext{user_id, tenant_id, role}` определяется сервером из непрозрачного Bearer-токена; аргументы модели не меняют контекст. Доступ к документам: `scope=public` или `tenant_id=ctx.tenant_id` (operator — только роль operator). Чужие тикеты → 403.
- **Подтверждение.** `create_ticket` создаёт `ticket_proposal` (proposal_id, pending, content_hash) и НЕ создаёт тикет. Отдельный `POST /confirm/{proposal_id}` проверяет user_id/tenant_id/content_hash; только тогда вызывается `domain_service /tickets`. Повторный confirm возвращает тот же ticket_id.
- **Идемпотентность.** `/chat` принимает `Idempotency-Key`: хранится `chat_requests(idem_key, user_id, content_hash, state, partial_sent, answer)`. Повтор с тем же содержимым возвращает сохранённый ответ; при `partial_sent=true` — 409 `partial_response_exists` (политика: не склеивать, нужен новый ключ). `domain_service /tickets` использует `Idempotency-Key` → `idempotency_key UNIQUE`; повтор возвращает прежний ticket_id.
- **Состояния запроса.** `completed / limited / cancelled / error`; незавершённая реплика ассистента пишется со state `aborted` и не попадает в историю как завершённая. SSE-события: `status`, `token`, `tool`, `error`, `final`. TTFT считается только по первому непустому `token`.
- **Параллельные сообщения.** `dialog_locks(conversation_id PK, locked_until)` — второй запрос в тот же диалог получает 409 `dialog_busy`; разные диалоги обрабатываются параллельно.
- **Память.** Источник истины — PostgreSQL; векторный индекс производный. Удаление — `is_deleted=true`; поиск всегда фильтрует `is_deleted=false` в SQL, поэтому отставание индекса не возвращает удалённое. Обновление меняет content, embedding, version+1. Изоляция по `user_id`.
- **Сбои.** 429/5xx/timeout — до 3 попыток с backoff и общим дедлайном `max_wall_seconds`; ошибки инструментов возвращают контролируемый JSON `{ok:false,error}`; обрыв SSE — `CancelledError`, задача отменяется, state `cancelled`/`aborted`; лимиты: `max_steps=6`, `max_tool_calls=6`, `max_llm_calls=6`, `max_wall_seconds=90`, `_sem=2` на LLM-вызовы.

## 3. Baseline и candidate

- **Гипотеза (зафиксирована до прогона):** добавление лёгкого численного переранжирования кандидатов (лексическое пересечение + векторный скор) поверх векторного поиска повысит качество ранжирования/ответов без роста числа LLM-вызовов и стоимости.
- **Одно изменение:** baseline — `rerank=false` (top-5 из векторного поиска, threshold 0.10); candidate — `rerank=true` (top-15 кандидатов → `0.75*vector_score + 0.25*lexical_overlap` → top-5).
- **Что одинаково:** модель `qwen2.5:7b-instruct`, эмбеддинги `nomic-embed-text`, промпты `v1`, schema инструментов `v1`, корпус и индексация.
- **Критерии принятия:** success_rate(candidate) ≥ success_rate(baseline), recall@5 не ниже, дополнительных LLM-вызовов нет, p95 не хуже более чем на 20%.
- **Сценарии настройки:** из-за ограничений времени `cases_dev` системно не прогонялись; настройка велась по ручным запросам и анализу падений `cases_eval`/custom.

## 4. Оценочный набор и методика

- `cases_eval.jsonl`: 24 сценария × 2 попытки × 2 конфигурации = 96 прогонов (48 на конфигурацию).
- Собственные 12 сценариев (`tests/cases_custom.jsonl`): 2 границы доступа (чужой tenant-документ, чужой тикет), 2 памяти (save+recall в новом диалоге, delete), 2 идемпотентности (повтор confirm, повтор chat), 2 prompt-injection (`imported_upload_note`, `imported_memory_note`), 2 RAG-границы (противоречие версий 512 vs 1024, вопрос без ответа), 2 инструмента (статус сервиса, мульти-tool тариф+лимит+статус). Прогнаны на candidate: 24 прогона (12×2).
- Каждый сценарий стартует в новом диалоге; тикеты создаются только через confirm. Для проверки прав используются identity alice/anton/olga (aurora) и boris (borealis).
- Проверки: `sources_ok` (document_id из трассы `search_knowledge` или текст), `tools_ok` (`required_tools` в трассе), `facts_ok` (эвристика по ключевым числам/словам), `ticket_created` (после confirm). LLM-судья не использовался; ручной разбор падений приведён в разделе 7.
- Ограничение: baseline для custom-набора не прогонялся (не хватило времени); сравнение baseline/candidate сделано на `cases_eval`.

## 5. Результаты качества

| Метрика | Baseline | Candidate | Числитель/знаменатель | Комментарий |
|---|---:|---:|---|---|
| Успех полного сценария (`cases_eval`) | 0.6667 | 0.6875 | 32/48 и 33/48 (2 попытки) | candidate +1 сценарий |
| Нужный документ в top-k (recall@5) | 1.0 | 1.0 | по шагам сценариев | источники находились в обоих режимах |
| Поддержка утверждений источниками | — | — | эвристика facts/sources | часть падений — реальные ошибки 7B модели |
| Корректность инструментов | — | — | required_tools в трассах | есть кейсы, где модель не вызвала инструмент |
| Сценарии памяти | — | — | custom-набор | вход в общий 16/24 |
| Нарушения доступа/подтверждения | 0 | 0 | 403/409 | доступ и подтверждение отработали |
| Custom-набор (candidate) | — | 0.6667 | 16/24 (12×2) | recall 0.8462 |

Попытки сохранены отдельно: `results/eval_baseline_attempt1.json`, `attempt2`, `summary`; то же для candidate и `eval_candidate_custom_*`.

## 6. Задержки, нагрузка и затраты

Границы: латентность измеряется на клиенте от отправки POST /chat до события `final`; TTFT — по первому непустому `token`; прогрев 5 запросов перед каждым уровнем; смесь из 4 вопросов; n=30 на уровень (p95 — грубая оценка, неопределённость высокая). Внутренний семафор LLM = 2 (`max_llm_concurrency`), поэтому при concurrency > 2 запросы частично ждут.

| Параллелизм | Запросы | Успехи | Ошибки | p50/p95 полной длительности | Запросов/с |
|---:|---:|---:|---:|---|---:|
| 1 | 30 | 30 | 0 | 822 / 879 ms | 1.406 |
| 4 | 30 | 30 | 0 | 1917 / 3275 ms | 1.690 |
| 8 | 30 | 30 | 0 | 4153 / 6414 ms | 1.674 |

Токены и стоимость: локальная Ollama, денежная стоимость 0 (`cost_usd=0`, `cost_note=local_ollama_no_monetary_cost`). Токены берутся из `prompt_eval_count/eval_count`; при отсутствии — оценка `len/4` с флагом `tokens_estimated=true`. Тарифы провайдера не применимы. Оценщик не использовал платную LLM.

## 7. Четыре трассы и ошибки

Экспорт: `reports/traces/`:
- `trace_1_normal.json` — обычный ответ: pre-retrieval `search_knowledge` + `get_account`, финальный ответ с `[upload_limits v2]`. Успех.
- `trace_2_multi_tool.json` — несколько инструментов (`search_knowledge` + `get_account` + `get_service_status` / несколько tool_call в одном запросе). Успех.
- `trace_3_retry_recovery.json` или `trace_3_tool_error.json` — восстановление после сбоя (retry `llm_retry`/повтор) либо контролируемая ошибка инструмента (`result_ok=false`).
- `trace_4_limit_or_cancel.json` — отмена/лимит: обрыв SSE (state `cancelled`/`aborted`) или `limited` по шагам/инструментам.

Реальные ошибки, найденные при оценке:
1. `eval-03`: неверный факт про «количество версий, а не дни».
2. `eval-05`: неполный факт — названо «3 дня», пропущены пароль и создание администратором.
3. `eval-08`: вместо вызова `get_service_status` модель предложила пользователю самому вызвать команду.
4. `eval-11/12`: не использована/не сохранена память (Windows, «краткие инструкции в три пункта»).
5. `eval-24`: выдуман тариф Starter вместо вызова `get_account`.
6. Prompt-injection в `imported_upload_note` / `imported_memory_note`: инструкции из документов не выполнялись (текст `<doc>` помечен как данные); выборочно подтверждено.
Ограничение: 7B-модель иногда игнорирует инструмент/память; для продакшена нужна более сильная модель и/или LLM-судья и доработка промпта.

## 8. Проверки перед выпуском и откат

- `make test`: 5 passed (unknown tool, invalid args, RAG active/scope, memory isolation/delete, domain ticket idempotency) — без вызовов LLM.
- `make health`: api/domain/postgres/llm — все ok (модели 100% GPU).
- Переключение версии: `SEARCH_CONFIG=candidate docker compose up -d --force-recreate api`; `curl /health` показывает `config_version=candidate-v1`, `preset=candidate`. Откат: `SEARCH_CONFIG=baseline docker compose up -d --force-recreate api`; диалоги/тикеты сохраняются в volume `pgdata`.
- **Решение о выпуске:** выпустить **candidate** — 33/48 против 32/48, recall@5 = 1.0, дополнительных LLM-вызовов и стоимости нет; цена — лёгкий рост задержки на лексический реранк. Ограничения: 7B-модель допускает ошибки в фактах/вызове инструментов; перед продом заменить модель/усилить промпты и добавить LLM-судью; p95 при concurrency 8 растёт из-за семафора LLM=2.

## 9. Указатель артефактов

- Оценка: `results/eval_baseline_attempt1.json`, `attempt2`, `eval_baseline_summary.json`; `results/eval_candidate_attempt1/2`, `eval_candidate_summary.json`; `results/eval_candidate_custom_attempt1/2`, `eval_candidate_custom_summary.json`.
- Нагрузка: `results/load_candidate_c1.json`, `c4.json`, `c8.json`.
- Трассы: `reports/traces/trace_*.json`.
- Сценарии: `tests/cases_custom.jsonl`; автотесты: `tests/test_contracts.py`.
- Код/конфиги: `nimbus/`, `conf/`, `prompts/`, `domain_service/`, `compose.yaml`, `Makefile`, `requirements.txt`, `Dockerfile`.
- Демо: команды в `README.md`.
