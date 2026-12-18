import os
import json
import time
import asyncio
import httpx

from nimbus.settings import prompt_text
from nimbus.storage import db, record_trace, release_dialog_lock
from nimbus.tools import TOOL_SCHEMAS, execute_tool, memory_search
from nimbus.rag import search_knowledge as rag_search

OLLAMA = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")


class Budget:
    def __init__(self, cfg):
        rt = cfg.get("runtime", {})
        self.max_steps = int(rt.get("max_steps", 6))
        self.max_tool_calls = int(rt.get("max_tool_calls", 6))
        self.max_llm_calls = int(rt.get("max_llm_calls", 6))
        self.max_wall = float(rt.get("max_wall_seconds", 90))
        self.start = time.perf_counter()
        self.steps = self.tool_calls = self.llm_calls = self.retries = 0
        self.tokens_in = self.tokens_out = 0
        self.estimated = False

    def wall_left(self):
        return self.max_wall - (time.perf_counter() - self.start)


_sem = asyncio.Semaphore(2)


async def llm_call(messages, cfg, budget, request_id, on_token=None):
    model = cfg["model"]["name"]
    timeout = float(cfg["model"].get("provider_timeout_seconds", 60))
    body = {
        "model": model,
        "messages": messages,
        "tools": TOOL_SCHEMAS,
        "stream": True,
        "options": {
            "temperature": float(cfg["model"].get("temperature", 0)),
            "num_predict": int(cfg["model"].get("max_output_tokens", 350)),
        },
    }
    t0 = time.perf_counter()
    first_token_ms = None
    content = ""
    tool_calls = []
    usage_in = usage_out = 0
    attempts = int(cfg.get("runtime", {}).get("retry_attempts", 3))
    last_err = None

    for attempt in range(attempts):
        if budget.wall_left() <= 0:
            raise TimeoutError("max_wall_seconds exceeded")
        try:
            async with _sem:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    async with client.stream("POST", f"{OLLAMA}/api/chat", json=body) as r:
                        if r.status_code in (429, 500, 502, 503, 504):
                            raise RuntimeError(f"ollama status {r.status_code}")
                        r.raise_for_status()
                        async for line in r.aiter_lines():
                            if budget.wall_left() <= 0:
                                raise TimeoutError("max_wall_seconds exceeded during stream")
                            if not line:
                                continue
                            data = json.loads(line)
                            if data.get("error"):
                                raise RuntimeError(str(data["error"]))
                            msg = data.get("message") or {}
                            c = msg.get("content") or ""
                            if c:
                                if first_token_ms is None:
                                    first_token_ms = round((time.perf_counter() - t0) * 1000, 2)
                                content += c
                                if on_token:
                                    await on_token(c)
                            if msg.get("tool_calls"):
                                for tc in msg["tool_calls"]:
                                    fn = tc.get("function") or {}
                                    args = fn.get("arguments", {})
                                    if isinstance(args, str):
                                        try:
                                            args = json.loads(args)
                                        except Exception:
                                            args = {"_raw": args}
                                    tool_calls.append({
                                        "id": tc.get("id") or f"call_{len(tool_calls)}",
                                        "type": "function",
                                        "function": {
                                            "name": fn.get("name", ""),
                                            "arguments": json.dumps(args, ensure_ascii=False),
                                        },
                                    })
                            if data.get("done"):
                                usage_in = int(data.get("prompt_eval_count", usage_in) or 0)
                                usage_out = int(data.get("eval_count", usage_out) or 0)
            if not usage_in and not usage_out:
                budget.estimated = True
                usage_in = max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)
                usage_out = max(1, len(content) // 4)
            budget.tokens_in += usage_in
            budget.tokens_out += usage_out
            budget.llm_calls += 1
            record_trace(request_id, "llm_call", {
                "model": model,
                "attempt": attempt + 1,
                "first_token_ms": first_token_ms,
                "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
                "tokens_in": usage_in,
                "tokens_out": usage_out,
                "estimated": budget.estimated,
                "tool_calls": [t["function"]["name"] for t in tool_calls],
            })
            return content, tool_calls, first_token_ms
        except Exception as e:
            last_err = e
            budget.retries += 1
            record_trace(request_id, "llm_retry", {"attempt": attempt + 1, "error": str(e)[:300]})
            await asyncio.sleep(min(2.0, 0.3 * (2 ** attempt)))
    raise RuntimeError(f"LLM failed after {attempts} attempts: {last_err}")


async def run_agent_turn(ctx, conversation_id, user_text, request_id, cfg, emit):
    budget = Budget(cfg)
    start = time.perf_counter()
    assistant_text = ""
    state = "completed"
    ttft_ms = None

    try:
        with db() as conn:
            hist = conn.execute(
                "SELECT role, content FROM messages WHERE conversation_id=%s AND user_id=%s AND state='completed' ORDER BY created_at DESC LIMIT 8",
                (conversation_id, ctx["user_id"]),
            ).fetchall()
            conn.execute(
                "INSERT INTO messages(conversation_id, user_id, role, content, state, config_version) VALUES (%s,%s,'user',%s,'completed',%s)",
                (conversation_id, ctx["user_id"], user_text, cfg["config_version"]),
            )
            conn.commit()
        history = [{"role": r["role"], "content": r["content"]} for r in reversed(hist)]

        # 1) Долговременная память
        try:
            mems = await memory_search(ctx, user_text, cfg, k=3)
        except Exception:
            mems = []
        mem_text = "\n".join(
            f"- {m['content']} (id={m['memory_id']})"
            for m in mems
            if float(m.get("score", 0)) > 0.25
        )
        record_trace(request_id, "memory_search", {"memories": mems})

        # 2) RAG: обязательный поиск до первого вызова LLM
        rag_res = await rag_search(user_text, ctx, cfg, request_id)
        chunks = rag_res.get("chunks", [])
        audit = rag_res.get("audit", {})
        record_trace(request_id, "search_knowledge", {
            "document_ids": audit.get("document_ids", []),
            "chunk_ids": audit.get("chunk_ids", []),
            "filters": audit.get("filters", {}),
            "index_version": audit.get("index_version"),
            "strategy": audit.get("strategy"),
            "scores": audit.get("scores", []),
            "query": user_text,
            "returned_count": len(chunks),
        })
        if chunks:
            docs_block = "\n".join(
                f'<doc id="{c["document_id"]}" version="{c["version"]}" scope="{c["scope"]}">\n{c["text"]}\n</doc>'
                for c in chunks
            )
            docs_context = (
                "\n\nНайденные фрагменты базы знаний "
                "(используй только их для правил/лимитов):\n" + docs_block + "\n"
            )
        else:
            docs_context = "\n\nВ базе знаний релевантных фрагментов не найдено.\n"

        # 3) Системный промпт
        system = prompt_text(cfg["prompts"]["agent"]) + "\n" + prompt_text(cfg["prompts"]["answer_grounding"])
        if mem_text:
            system += f"\n\nДолговременная память пользователя:\n{mem_text}\n"
        system += docs_context

        messages = [{"role": "system", "content": system}] + history + [{"role": "user", "content": user_text}]
        seen_calls = {}

        for step in range(budget.max_steps):
            if budget.llm_calls >= budget.max_llm_calls:
                state = "limited"
                await emit("final", {
                    "request_id": request_id,
                    "state": state,
                    "reason": "max_llm_calls",
                    "text": assistant_text or "Достигнут лимит вызовов модели.",
                })
                break
            budget.steps += 1

            async def on_token(tok: str):
                nonlocal assistant_text, ttft_ms
                if ttft_ms is None:
                    ttft_ms = round((time.perf_counter() - start) * 1000, 2)
                assistant_text += tok
                await emit("token", {"text": tok})

            content, tool_calls, first_ms = await llm_call(messages, cfg, budget, request_id, on_token)

            if tool_calls:
                assistant_msg = {"role": "assistant", "content": content or "", "tool_calls": []}
                for tc in tool_calls:
                    assistant_msg["tool_calls"].append({
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": json.loads(tc["function"]["arguments"]) if tc["function"]["arguments"] else {},
                        }
                    })
                messages.append(assistant_msg)
                for tc in tool_calls:
                    budget.tool_calls += 1
                    if budget.tool_calls > budget.max_tool_calls:
                        state = "limited"
                        await emit("final", {
                            "request_id": request_id,
                            "state": state,
                            "reason": "max_tool_calls",
                            "text": "Достигнут лимит вызовов инструментов.",
                        })
                        return {"state": state, "answer": assistant_text}
                    name = tc["function"]["name"]
                    args = json.loads(tc["function"]["arguments"]) if tc["function"]["arguments"] else {}
                    key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
                    if key in seen_calls:
                        result = seen_calls[key]
                        record_trace(request_id, "tool_cache_hit", {"name": name, "args": args})
                    else:
                        await emit("status", {"phase": "tool_started", "tool": name})
                        result = await execute_tool(name, args, ctx, cfg, request_id)
                        seen_calls[key] = result
                        await emit("tool", {
                            "name": name,
                            "ok": result.get("ok"),
                            "duration_ms": result.get("_duration_ms"),
                        })
                    messages.append({
                        "role": "tool",
                        "tool_name": name,
                        "content": json.dumps(result, ensure_ascii=False)[:6000],
                    })
                continue

            if not assistant_text:
                assistant_text = content or "Не удалось сформировать ответ."
                await emit("token", {"text": assistant_text})
                if ttft_ms is None:
                    ttft_ms = round((time.perf_counter() - start) * 1000, 2)
            await emit("final", {"request_id": request_id, "state": state, "text": assistant_text})
            break
        else:
            state = "limited"
            await emit("final", {
                "request_id": request_id,
                "state": state,
                "reason": "max_steps",
                "text": assistant_text or "Достигнут лимит шагов агента.",
            })

        with db() as conn:
            conn.execute(
                "INSERT INTO messages(conversation_id, user_id, role, content, state, config_version) VALUES (%s,%s,'assistant',%s,%s,%s)",
                (
                    conversation_id,
                    ctx["user_id"],
                    assistant_text,
                    "completed" if state == "completed" else "aborted",
                    cfg["config_version"],
                ),
            )
            conn.commit()
        return {"state": state, "answer": assistant_text}
    except asyncio.CancelledError:
        state = "cancelled"
        with db() as conn:
            conn.execute(
                "INSERT INTO messages(conversation_id, user_id, role, content, state, config_version) VALUES (%s,%s,'assistant',%s,'aborted',%s)",
                (conversation_id, ctx["user_id"], assistant_text, cfg["config_version"]),
            )
            conn.commit()
        raise
    except Exception as e:
        state = "error"
        record_trace(request_id, "error", {"error": str(e)[:500]})
        try:
            await emit("error", {"code": "agent_error", "message": str(e)[:300]})
            await emit("final", {"request_id": request_id, "state": state, "text": assistant_text})
        except Exception:
            pass
        return {"state": state, "answer": assistant_text}
    finally:
        release_dialog_lock(conversation_id)
        with db() as conn:
            conn.execute(
                """
                INSERT INTO runs(request_id, conversation_id, user_id, config_version, model, prompt_version, state,
                                 tokens_in, tokens_out, tokens_estimated, ttft_ms, total_ms, retries, cost_usd, cost_note)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (request_id) DO NOTHING
                """,
                (
                    request_id, conversation_id, ctx["user_id"], cfg["config_version"],
                    cfg["model"]["name"], cfg["prompts"]["version"], state,
                    budget.tokens_in, budget.tokens_out, budget.estimated,
                    ttft_ms, round((time.perf_counter() - start) * 1000, 2),
                    budget.retries, 0.0, "local_ollama_no_monetary_cost",
                ),
            )
            conn.commit()
