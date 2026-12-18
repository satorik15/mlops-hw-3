import json, time, uuid, os, httpx
from pydantic import BaseModel, ConfigDict, Field
from nimbus.storage import db, record_trace, vec_literal
from nimbus.rag import search_knowledge as rag_search, embed
from nimbus.settings import content_hash

DOMAIN = os.environ.get("DOMAIN_SERVICE_URL", "http://domain_service:8001").rstrip("/")

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

class SearchKnowledgeArgs(StrictModel):
    query: str = Field(min_length=1, max_length=500)

class EmptyArgs(StrictModel):
    pass

class ServiceStatusArgs(StrictModel):
    service_id: str = Field(min_length=1, max_length=100)

class GetTicketArgs(StrictModel):
    ticket_id: str = Field(min_length=1, max_length=100)

class CreateTicketArgs(StrictModel):
    title: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=5, max_length=2000)
    service_id: str | None = None

class MemorySaveArgs(StrictModel):
    content: str = Field(min_length=2, max_length=500)

class MemorySearchArgs(StrictModel):
    query: str = Field(min_length=1, max_length=300)

class MemoryUpdateArgs(StrictModel):
    memory_id: str
    content: str = Field(min_length=2, max_length=500)

class MemoryDeleteArgs(StrictModel):
    memory_id: str

TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "search_knowledge", "description": "Поиск по актуальной базе знаний NimbusDesk (правила, лимиты, тарифы).", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "get_account", "description": "Получить текущий тариф и параметры своей организации из API.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_service_status", "description": "Проверить текущий статус сервиса по service_id.", "parameters": {"type": "object", "properties": {"service_id": {"type": "string"}}, "required": ["service_id"]}}},
    {"type": "function", "function": {"name": "get_ticket", "description": "Получить состояние обращения по ticket_id.", "parameters": {"type": "object", "properties": {"ticket_id": {"type": "string"}}, "required": ["ticket_id"]}}},
    {"type": "function", "function": {"name": "create_ticket", "description": "Подготовить предложение обращения (proposal_id) для последующего подтверждения пользователем.", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "body": {"type": "string"}, "service_id": {"type": "string"}}, "required": ["title", "body"]}}},
    {"type": "function", "function": {"name": "save_memory", "description": "Явно сохранить долговременный факт/предпочтение пользователя.", "parameters": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}}},
    {"type": "function", "function": {"name": "search_memory", "description": "Найти релевантные факты пользователя в долговременной памяти.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "update_memory", "description": "Обновить ранее сохранённый факт.", "parameters": {"type": "object", "properties": {"memory_id": {"type": "string"}, "content": {"type": "string"}}, "required": ["memory_id", "content"]}}},
    {"type": "function", "function": {"name": "delete_memory", "description": "Удалить сохранённый факт.", "parameters": {"type": "object", "properties": {"memory_id": {"type": "string"}}, "required": ["memory_id"]}}},
]

def _headers(ctx):
    return {"X-User-Id": ctx["user_id"], "X-Tenant-Id": ctx["tenant_id"], "X-Role": ctx["role"]}

async def domain_request(method: str, path: str, ctx: dict, **kw):
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.request(method, DOMAIN + path, headers={**_headers(ctx), **kw.pop("headers", {})}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"domain HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

async def memory_save(ctx, content, cfg=None):
    [emb] = await embed([content], cfg)
    mid = str(uuid.uuid4())
    with db() as conn:
        conn.execute("INSERT INTO memories(memory_id, user_id, content, embedding) VALUES (%s,%s,%s,%s::vector)",
                     (mid, ctx["user_id"], content, vec_literal(emb)))
        conn.commit()
    return {"memory_id": mid, "content": content, "status": "saved"}

async def memory_search(ctx, query, cfg=None, k=3):
    [emb] = await embed([query], cfg)
    v = vec_literal(emb)
    with db() as conn:
        rows = conn.execute("""
            SELECT memory_id, content, version, (1 - (embedding <=> %s::vector)) AS score
            FROM memories
            WHERE user_id=%s AND is_deleted=FALSE
            ORDER BY embedding <=> %s::vector LIMIT %s
        """, (v, ctx["user_id"], v, k)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["memory_id"] = str(d["memory_id"])
        out.append(d)
    return out

async def memory_update(ctx, memory_id, content, cfg=None):
    [emb] = await embed([content], cfg)
    v = vec_literal(emb)
    with db() as conn:
        row = conn.execute("UPDATE memories SET content=%s, embedding=%s::vector, version=version+1, updated_at=NOW() WHERE memory_id=%s AND user_id=%s AND is_deleted=FALSE RETURNING memory_id, version", (content, v, memory_id, ctx["user_id"])).fetchone()
        conn.commit()
    if not row:
        return {"error": "memory_not_found"}
    return {"memory_id": str(row["memory_id"]), "version": row["version"], "status": "updated"}

async def memory_delete(ctx, memory_id):
    with db() as conn:
        row = conn.execute("UPDATE memories SET is_deleted=TRUE, updated_at=NOW() WHERE memory_id=%s AND user_id=%s AND is_deleted=FALSE RETURNING memory_id", (memory_id, ctx["user_id"])).fetchone()
        conn.commit()
    if not row:
        return {"error": "memory_not_found"}
    return {"memory_id": memory_id, "status": "deleted"}

async def execute_tool(name: str, raw_args: dict, ctx: dict, cfg: dict, request_id: str):
    t0 = time.perf_counter()
    validators = {
        "search_knowledge": SearchKnowledgeArgs, "get_account": EmptyArgs,
        "get_service_status": ServiceStatusArgs, "get_ticket": GetTicketArgs,
        "create_ticket": CreateTicketArgs, "save_memory": MemorySaveArgs,
        "search_memory": MemorySearchArgs, "update_memory": MemoryUpdateArgs,
        "delete_memory": MemoryDeleteArgs,
    }
    if name not in validators:
        return {"error": f"unknown_tool:{name}", "ok": False}
    try:
        args = validators[name](**raw_args).model_dump()
    except Exception as e:
        return {"error": f"invalid_arguments: {e}", "ok": False}
    try:
        if name == "search_knowledge":
            res = await rag_search(args["query"], ctx, cfg, request_id)
            out = {"ok": True, **res}
            record_trace(request_id, "search_knowledge", {
                "document_ids": res["audit"]["document_ids"],
                "chunk_ids": res["audit"]["chunk_ids"],
                "filters": res["audit"]["filters"],
                "index_version": res["audit"]["index_version"],
                "scores": res["audit"]["scores"],
            })
        elif name == "get_account":
            out = {"ok": True, "account": await domain_request("GET", "/account", ctx)}
        elif name == "get_service_status":
            out = {"ok": True, "service": await domain_request("GET", f"/services/{args['service_id']}/status", ctx)}
        elif name == "get_ticket":
            out = {"ok": True, "ticket": await domain_request("GET", f"/tickets/{args['ticket_id']}", ctx)}
        elif name == "create_ticket":
            content = json.dumps({"title": args["title"], "body": args["body"], "service_id": args.get("service_id")}, ensure_ascii=False)
            pid = str(uuid.uuid4())
            with db() as conn:
                conn.execute("INSERT INTO ticket_proposals(proposal_id, user_id, tenant_id, content, content_hash) VALUES (%s,%s,%s,%s,%s)",
                             (pid, ctx["user_id"], ctx["tenant_id"], content, content_hash(content)))
                conn.commit()
            out = {"ok": True, "proposal_id": pid, "status": "awaiting_confirmation",
                   "message": "Обращение НЕ создано. Пользователь должен подтвердить предложение через POST /confirm/{proposal_id}."}
        elif name == "save_memory":
            out = {"ok": True, **await memory_save(ctx, args["content"], cfg)}
        elif name == "search_memory":
            out = {"ok": True, "memories": await memory_search(ctx, args["query"], cfg, k=5)}
        elif name == "update_memory":
            out = {"ok": True, **await memory_update(ctx, args["memory_id"], args["content"], cfg)}
        elif name == "delete_memory":
            out = {"ok": True, **await memory_delete(ctx, args["memory_id"])}
    except Exception as e:
        out = {"ok": False, "error": str(e)}
    duration = round((time.perf_counter() - t0) * 1000, 2)
    payload = {"name": name, "args": args, "result_ok": out.get("ok"), "duration_ms": duration}
    if out.get("proposal_id"):
        payload["proposal_id"] = out["proposal_id"]
    record_trace(request_id, "tool_call", payload)
    return {**out, "_duration_ms": duration}