# NimbusDesk — ДЗ 3 (MLOps): RAG-агент поддержки

## Что это
Агент поддержки NimbusDesk: поиск по актуальной базе знаний (RAG), долговременная память, вызов инструментов через отдельный HTTP-сервис, потоковые ответы через SSE, подтверждение создания обращений, лимиты и трассировка.

## Требования
- Windows 11 / Linux / macOS, Docker Desktop (WSL2 на Windows), GPU опционально (проверено на RTX 5070 Ti 16 ГБ).
- Ollama локально:
  - `ollama pull qwen2.5:7b-instruct`
  - `ollama pull nomic-embed-text`
- `OLLAMA_HOST=0.0.0.0:11434` (переменная окружения Windows, чтобы контейнер видел Ollama).
- Git Bash и GNU make.

## Запуск из чистого клона
~~~bash
cp .env.example .env
make up
make health
make seed
make seed          # повторный запуск идемпотентен
make test
~~~

## Команды
| Команда | Назначение |
|---|---|
| `make up [CONFIG=baseline|candidate]` | Собрать и запустить окружение |
| `make health` | Проверить api/domain/postgres/llm |
| `make seed` | Идемпотентно проиндексировать `data/knowledge.jsonl` |
| `make test` | Автотесты без платных вызовов |
| `make eval CONFIG=baseline` | Оценка 24 сценариев × 2 попытки |
| `make load CONFIG=candidate CONCURRENCY=4` | Нагрузка 5 прогрев + 30 запросов |
| `make down` | Остановить сервисы с сохранением данных |
| `make clean` | Удалить `pgdata` (все данные проекта) |

## Переключение baseline ↔ candidate
~~~bash
SEARCH_CONFIG=candidate docker compose up -d --force-recreate api
curl -s http://localhost:8000/health

SEARCH_CONFIG=baseline docker compose up -d --force-recreate api
~~~
Диалоги и тикеты хранятся в Postgres (volume `pgdata`) и переживают переключение.

## CLI
~~~bash
docker compose exec -T api python -m nimbus.cli chat "Можно загрузить файл 800 МиБ на Team?" --token alice-token
docker compose exec -T api python -m nimbus.cli confirm <proposal_id> --token alice-token
docker compose exec -T api python -m nimbus.cli memory save "предпочитает Linux" --token alice-token
docker compose exec -T api python -m nimbus.cli memory search "Linux" --token alice-token
docker compose exec -T api python -m nimbus.cli memory delete <memory_id> --token alice-token
~~~

## Dev-токены
В `nimbus/settings.py`: `alice-token`, `anton-token`, `olga-token`, `boris-token` (и совместимые `alice-token-abc123`, `bob-token-def456`, `carol-token-ghi789`, `op-acme-xyz`, `op-globex-xyz`). Для eval доступны `eval:<user>:<tenant>:<role>` при `ALLOW_EVAL_TOKENS=1`.

## Структура
- `nimbus/` — агент, API, RAG, инструменты, память, seed, eval/load, CLI.
- `domain_service/` — HTTP-сервис над `service_state.json`.
- `conf/` — YAML-конфиги (`baseline`/`candidate`, модель, поиск, лимиты).
- `prompts/` — MD-подсказки.
- `data/` — выданные данные.
- `results/` — результаты eval/load/трасс.
- `reports/` — `REPORT.md`, `REPORT_TEMPLATE.md`, `traces/`.
- `tests/` — автотесты и `cases_custom.jsonl`.

## Ограничения
Локальная 7B-модель иногда ошибается в фактах/выборе инструмента (см. `reports/REPORT.md`, раздел 7). Внутренний семафор LLM = 2; при concurrency 8 растёт p95. Денежная стоимость 0 (локальная Ollama).
