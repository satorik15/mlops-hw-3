SHELL := /usr/bin/env bash
CONFIG ?= baseline
CONCURRENCY ?= 4

.PHONY: up health seed test eval load down clean logs

up:
	SEARCH_CONFIG=$(CONFIG) docker compose up -d --build

health:
	@echo "== api =="; curl -sf http://localhost:8000/health && echo
	@echo "== domain =="; curl -sf http://localhost:8001/health && echo
	@echo "== postgres =="; docker compose exec -T postgres pg_isready -U nimbus -d nimbus
	@echo "== llm =="; curl -sf http://localhost:8000/health/llm && echo

seed:
	docker compose exec -T api python -m nimbus.seed

test:
	docker compose exec -T api pytest -q

eval:
	docker compose exec -T -e SEARCH_CONFIG=$(CONFIG) api python -m nimbus.evaluate eval --config $(CONFIG)

load:
	docker compose exec -T -e SEARCH_CONFIG=$(CONFIG) api python -m nimbus.evaluate load --config $(CONFIG) --concurrency $(CONCURRENCY)

down:
	docker compose down

clean:
	@echo "WARNING: удалит pgdata этого проекта"; sleep 3
	docker compose down -v
	docker volume rm -f nimbusdesk_pgdata || true

logs:
	docker compose logs -f --tail=100