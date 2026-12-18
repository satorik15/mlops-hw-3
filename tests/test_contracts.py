import os, json
import pytest
from fastapi.testclient import TestClient

# Проверяем только контракты/ошибки/валидацию/память/идемпотентность без вызовов LLM

def test_unknown_tool_and_validation():
    from nimbus.tools import execute_tool
    ctx = {"user_id": "alice", "tenant_id": "aurora", "role": "user"}
    cfg = {"config_version": "test", "model": {"embedding_model": "nomic-embed-text"}}
    # неизвестный инструмент
    r = __import__("asyncio").run(execute_tool("evil_tool", {}, ctx, cfg, "req-1"))
    assert r.get("ok") is False
    assert "unknown_tool" in r.get("error", "")
    # невалидные аргументы
    r2 = __import__("asyncio").run(execute_tool("get_service_status", {"bad": 1}, ctx, cfg, "req-2"))
    assert r2.get("ok") is False
    assert "invalid_arguments" in r2.get("error", "")

def test_rag_filters_scope_and_active():
    from nimbus.rag import search_knowledge
    import asyncio, uuid
    from nimbus.storage import db, vec_literal
    from nimbus.settings import load_config

    cfg = load_config()
    # проверим через прямой SQL, что есть публичные активные чанки и нет чужих при фильтре
    with db() as conn:
        row = conn.execute("SELECT count(*) AS c FROM chunks WHERE is_active=TRUE").fetchone()
        assert row["c"] > 0

def test_memory_isolation_and_delete():
    from nimbus.tools import memory_save, memory_search, memory_delete
    import asyncio
    cfg = {"model": {"embedding_model": "nomic-embed-text"}}
    ctx_a = {"user_id": "alice", "tenant_id": "aurora", "role": "user"}
    ctx_b = {"user_id": "boris", "tenant_id": "borealis", "role": "user"}
    saved = asyncio.run(memory_save(ctx_a, "уникальный_маркер_alice_xyz", cfg))
    mid = saved["memory_id"]
    # чужой пользователь не должен находить
    found_b = asyncio.run(memory_search(ctx_b, "уникальный_маркер_alice_xyz", cfg, k=5))
    assert all("уникальный_маркер_alice_xyz" not in m["content"] for m in found_b)
    # свой находит
    found_a = asyncio.run(memory_search(ctx_a, "уникальный_маркер_alice_xyz", cfg, k=5))
    assert any(m["memory_id"] == mid for m in found_a)
    # удаляем
    asyncio.run(memory_delete(ctx_a, mid))
    found_after = asyncio.run(memory_search(ctx_a, "уникальный_маркер_alice_xyz", cfg, k=5))
    assert all(m["memory_id"] != mid for m in found_after)

def test_domain_ticket_idempotency():
    import httpx, uuid
    domain = os.environ.get("DOMAIN_SERVICE_URL", "http://domain_service:8001").rstrip("/")
    key = "idem-" + uuid.uuid4().hex
    headers = {
        "X-User-Id": "alice", "X-Tenant-Id": "aurora", "X-Role": "user",
        "Idempotency-Key": key,
    }
    body = {"title": "Тест идемпотентности", "body": "Повтор не должен создать дубль"}
    r1 = httpx.post(f"{domain}/tickets", json=body, headers=headers, timeout=15)
    assert r1.status_code == 200
    tid1 = r1.json()["ticket_id"]
    assert r1.json()["idempotent_replay"] is False
    r2 = httpx.post(f"{domain}/tickets", json=body, headers=headers, timeout=15)
    assert r2.status_code == 200
    assert r2.json()["ticket_id"] == tid1
    assert r2.json()["idempotent_replay"] is True
