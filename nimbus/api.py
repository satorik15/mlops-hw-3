import os, json, uuid, asyncio
from typing import Optional
from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel
import httpx
from nimbus.settings import load_config, resolve_token, content_hash
from nimbus.storage import db, init_schema, record_trace, acquire_dialog_lock
from nimbus.agent import run_agent_turn
from nimbus.tools import domain_request, memory_save, memory_search, memory_update, memory_delete

app = FastAPI(title="NimbusDesk Agent API")

def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

@app.on_event("startup")
def startup():
    init_schema()

def get_ctx(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    ctx = resolve_token(authorization.split(" ", 1)[1].strip())
    if not ctx:
        raise HTTPException(401, "invalid token")
    return ctx

@app.get("/health")
def health():
    cfg = load_config()
    return {"status": "ok", "service": "api", "config_version": cfg.get("config_version"), "preset": cfg.get("preset", {}).get("preset")}

@app.get("/health/llm")
async def health_llm():
    base = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{base}/api/tags")
            r.raise_for_status()
            names = [m["name"] for m in r.json().get("models", [])]
            wanted = os.environ.get("LLM_MODEL", "qwen2.5:7b-instruct-q4_K_M")
            embed = os.environ.get("EMBED_MODEL", "nomic-embed-text")
            return {"ok": any(wanted in n for n in names) and any(embed in n for n in names), "models": names, "wanted": wanted, "embed": embed}
    except Exception as e:
        return JSONResponse(503, {"ok": False, "error": str(e)})

class ChatIn(BaseModel):
    message: str
    conversation_id: Optional[str] = None

@app.post("/chat")
async def chat(body: ChatIn, request: Request, authorization: str | None = Header(None), idempotency_key: str | None = Header(None)):
    ctx = get_ctx(authorization)
    cfg = load_config()
    req_id = str(uuid.uuid4())
    conv_id = body.conversation_id or str(uuid.uuid4())
    chash = content_hash(body.message + "|" + conv_id)

    with db() as conn:
        conn.execute("INSERT INTO conversations(conversation_id, user_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (conv_id, ctx["user_id"]))
        row = conn.execute("SELECT user_id FROM conversations WHERE conversation_id=%s", (conv_id,)).fetchone()
        if row and row["user_id"] != ctx["user_id"]:
            raise HTTPException(403, "conversation belongs to another user")
        conn.commit()

    if idempotency_key:
        with db() as conn:
            row = conn.execute("SELECT * FROM chat_requests WHERE idem_key=%s", (idempotency_key,)).fetchone()
            if row:
                if row["user_id"] != ctx["user_id"] or row["content_hash"] != chash:
                    return JSONResponse(409, {"error": "idempotency_key_conflict"})
                if row["state"] == "in_progress":
                    return JSONResponse(409, {"error": "request_in_progress"})
                if row["partial_sent"]:
                    return JSONResponse(409, {"error": "partial_response_exists", "policy": "new_idempotency_key_required"})
                if row["state"] == "completed" and row["answer"]:
                    answer = row["answer"]
                    async def replay():
                        yield sse("status", {"phase": "replay"})
                        yield sse("token", {"text": answer})
                        yield sse("final", {"request_id": row["request_id"], "state": "completed", "text": answer})
                    return StreamingResponse(replay(), media_type="text/event-stream")
                return JSONResponse(409, {"error": "previous_request_failed", "state": row["state"]})
            conn.execute("INSERT INTO chat_requests(idem_key, user_id, content_hash, request_id, state) VALUES (%s,%s,%s,%s,'in_progress')", (idempotency_key, ctx["user_id"], chash, req_id))
            conn.commit()

    if not acquire_dialog_lock(conv_id):
        if idempotency_key:
            with db() as conn:
                conn.execute("UPDATE chat_requests SET state='error' WHERE idem_key=%s", (idempotency_key,))
                conn.commit()
        return JSONResponse(409, {"error": "dialog_busy"})

    queue = asyncio.Queue()
    partial_sent = {"v": False}
    agent_task = None

    async def emit(event, data):
        if event == "token" and data.get("text"):
            partial_sent["v"] = True
        await queue.put((event, data))

    async def runner():
        try:
            result = await run_agent_turn(ctx, conv_id, body.message, req_id, cfg, emit)
            if idempotency_key:
                with db() as conn:
                    conn.execute("UPDATE chat_requests SET state=%s, partial_sent=%s, answer=%s WHERE idem_key=%s", (result["state"], partial_sent["v"], result.get("answer"), idempotency_key))
                    conn.commit()
        except asyncio.CancelledError:
            if idempotency_key:
                with db() as conn:
                    conn.execute("UPDATE chat_requests SET state='cancelled', partial_sent=%s WHERE idem_key=%s", (partial_sent["v"], idempotency_key))
                    conn.commit()
            raise
        except Exception as e:
            await emit("error", {"code": "agent_error", "message": str(e)[:300]})
            await emit("final", {"request_id": req_id, "state": "error", "text": ""})
            if idempotency_key:
                with db() as conn:
                    conn.execute("UPDATE chat_requests SET state='error', partial_sent=%s WHERE idem_key=%s", (partial_sent["v"], idempotency_key))
                    conn.commit()
        finally:
            await queue.put(None)

    agent_task = asyncio.create_task(runner())

    async def event_gen():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                yield sse(event, data)
        except asyncio.CancelledError:
            agent_task.cancel()
            raise
        finally:
            if not agent_task.done():
                agent_task.cancel()

    return StreamingResponse(event_gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.post("/confirm/{proposal_id}")
async def confirm(proposal_id: str, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    with db() as conn:
        row = conn.execute("SELECT * FROM ticket_proposals WHERE proposal_id=%s", (proposal_id,)).fetchone()
    if not row:
        raise HTTPException(404, "proposal not found")
    if row["user_id"] != ctx["user_id"] or row["tenant_id"] != ctx["tenant_id"]:
        raise HTTPException(403, "proposal belongs to another user")
    if row["status"] == "confirmed" and row["ticket_id"]:
        return {"proposal_id": proposal_id, "ticket_id": row["ticket_id"], "status": "confirmed", "idempotent": True}
    if row["status"] != "pending":
        raise HTTPException(409, f"proposal status is {row['status']}")
    content = json.loads(row["content"])
    try:
        resp = await domain_request("POST", "/tickets", ctx, json=content, headers={"Idempotency-Key": proposal_id})
    except Exception as e:
        raise HTTPException(502, f"domain service error: {e}")
    with db() as conn:
        conn.execute("UPDATE ticket_proposals SET status='confirmed', ticket_id=%s WHERE proposal_id=%s", (resp["ticket_id"], proposal_id))
        conn.commit()
    record_trace(f"confirm:{proposal_id}", "ticket_confirmed", {"proposal_id": proposal_id, "ticket_id": resp["ticket_id"]})
    return {"proposal_id": proposal_id, "ticket_id": resp["ticket_id"], "status": "confirmed", "idempotent": resp.get("idempotent_replay", False)}

class MemoryIn(BaseModel):
    content: str

@app.post("/memory")
async def post_memory(body: MemoryIn, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    return await memory_save(ctx, body.content, load_config())

@app.get("/memory/search")
async def get_memory_search(q: str, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    return {"memories": await memory_search(ctx, q, load_config(), k=5)}

@app.patch("/memory/{memory_id}")
async def patch_memory(memory_id: str, body: MemoryIn, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    return await memory_update(ctx, memory_id, body.content, load_config())

@app.delete("/memory/{memory_id}")
async def del_memory(memory_id: str, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    return await memory_delete(ctx, memory_id)

@app.get("/ticket/{ticket_id}")
async def get_ticket_proxy(ticket_id: str, authorization: str | None = Header(None)):
    ctx = get_ctx(authorization)
    try:
        return await domain_request("GET", f"/tickets/{ticket_id}", ctx)
    except RuntimeError as e:
        msg = str(e)
        if "403" in msg:
            raise HTTPException(403, msg)
        if "404" in msg:
            raise HTTPException(404, msg)
        raise HTTPException(502, msg)

@app.get("/traces/{request_id}")
def get_traces(request_id: str, authorization: str | None = Header(None)):
    get_ctx(authorization)
    with db() as conn:
        rows = conn.execute("SELECT kind, payload, created_at FROM traces WHERE request_id=%s ORDER BY id", (request_id,)).fetchall()
        run = conn.execute("SELECT * FROM runs WHERE request_id=%s", (request_id,)).fetchone()
    return {"run": run, "traces": rows}