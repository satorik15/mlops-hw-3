import os, time
import httpx
from nimbus.settings import load_config
from nimbus.storage import db, vec_literal

OLLAMA = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434").rstrip("/")

async def _embed_one_batch(client, model, texts, timeout=180):
    r = await client.post(
        f"{OLLAMA}/api/embed",
        json={"model": model, "input": texts},
        timeout=timeout,
    )
    if r.status_code == 200:
        data = r.json()
        if "embeddings" in data:
            return data["embeddings"]
    out = []
    for t in texts:
        r2 = await client.post(
            f"{OLLAMA}/api/embeddings",
            json={"model": model, "prompt": t},
            timeout=timeout,
        )
        r2.raise_for_status()
        out.append(r2.json()["embedding"])
    return out

async def embed(texts: list[str], cfg: dict | None = None) -> list[list[float]]:
    model = (cfg or {}).get("model", {}).get("embedding_model") or os.environ.get("EMBED_MODEL", "nomic-embed-text")
    batch_size = 4
    out = []
    async with httpx.AsyncClient() as client:
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            print(f"[embed] {model}: batch {i // batch_size + 1}/{(len(texts) + batch_size - 1) // batch_size} ({len(batch)} texts)")
            embs = await _embed_one_batch(client, model, batch)
            out.extend(embs)
    return out

def chunk_text(text: str, size: int = 700, overlap: int = 80) -> list[str]:
    text = " ".join(text.split())
    if len(text) <= size:
        return [text] if text else []
    chunks, i = [], 0
    while i < len(text):
        chunks.append(text[i:i + size])
        i += size - overlap
    return chunks

def lexical_overlap(q: str, text: str) -> float:
    qw = {w.strip(".,!?;:()[]\"'").lower() for w in q.split() if len(w) > 2}
    if not qw:
        return 0.0
    tw = {w.strip(".,!?;:()[]\"'").lower() for w in text.split()}
    return len(qw & tw) / len(qw)

async def search_knowledge(query: str, ctx: dict, cfg: dict | None = None, request_id: str | None = None):
    cfg = cfg or load_config()
    rcfg = cfg.get("retrieval", {})
    scfg = cfg.get("search", {})
    top_k = int(rcfg.get("top_k", 5))
    threshold = float(rcfg.get("score_threshold", 0.10))
    rerank = bool(scfg.get("rerank", False))
    cand_k = int(rcfg.get("rerank_candidates", 15)) if rerank else top_k
    t0 = time.perf_counter()
    [emb] = await embed([query], cfg)
    v = vec_literal(emb)
    tenant, role = ctx["tenant_id"], ctx["role"]
    sql = """
        SELECT chunk_id, document_id, version, scope, tenant_id, title, text,
               (1 - (embedding <=> %s::vector)) AS score
        FROM chunks
        WHERE is_active = TRUE
          AND (scope = 'public'
               OR (scope = 'tenant' AND tenant_id = %s)
               OR (scope = 'operator' AND %s = 'operator' AND (tenant_id IS NULL OR tenant_id = %s)))
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """
    with db() as conn:
        rows = conn.execute(sql, (v, tenant, role, tenant, v, cand_k)).fetchall()
    candidates = [dict(r) for r in rows]
    filtered = [c for c in candidates if float(c["score"]) >= threshold]
    if rerank:
        for c in filtered:
            c["rerank_score"] = round(0.75 * float(c["score"]) + 0.25 * lexical_overlap(query, c["text"]), 4)
        filtered.sort(key=lambda c: c["rerank_score"], reverse=True)
    result = filtered[:top_k]
    return {
        "chunks": result,
        "audit": {
            "query": query,
            "filters": {"is_active": True, "tenant_id": tenant, "role": role},
            "index_version": cfg.get("config_version", "unknown"),
            "strategy": scfg.get("strategy", "baseline"),
            "candidates_count": len(candidates),
            "returned_count": len(result),
            "scores": [float(c["score"]) for c in result],
            "chunk_ids": [c["chunk_id"] for c in result],
            "document_ids": [c["document_id"] for c in result],
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        },
    }

def chunk_text(text: str, size: int = 700, overlap: int = 80) -> list[str]:
    text = " ".join(text.split())
    if len(text) <= size:
        return [text] if text else []
    chunks, i = [], 0
    while i < len(text):
        chunks.append(text[i:i+size])
        i += size - overlap
    return chunks

def lexical_overlap(q: str, text: str) -> float:
    qw = {w.strip(".,!?;:()[]\"'").lower() for w in q.split() if len(w) > 2}
    if not qw:
        return 0.0
    tw = {w.strip(".,!?;:()[]\"'").lower() for w in text.split()}
    return len(qw & tw) / len(qw)

async def search_knowledge(query: str, ctx: dict, cfg: dict | None = None, request_id: str | None = None):
    cfg = cfg or load_config()
    rcfg = cfg.get("retrieval", {})
    scfg = cfg.get("search", {})
    top_k = int(rcfg.get("top_k", 5))
    threshold = float(rcfg.get("score_threshold", 0.10))
    rerank = bool(scfg.get("rerank", False))
    cand_k = int(rcfg.get("rerank_candidates", 15)) if rerank else top_k
    t0 = time.perf_counter()
    [emb] = await embed([query], cfg)
    v = vec_literal(emb)
    tenant, role = ctx["tenant_id"], ctx["role"]
    sql = """
        SELECT chunk_id, document_id, version, scope, tenant_id, title, text,
               (1 - (embedding <=> %s::vector)) AS score
        FROM chunks
        WHERE is_active = TRUE
          AND (scope = 'public'
               OR (scope = 'tenant' AND tenant_id = %s)
               OR (scope = 'operator' AND %s = 'operator' AND (tenant_id IS NULL OR tenant_id = %s)))
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """
    with db() as conn:
        rows = conn.execute(sql, (v, tenant, role, tenant, v, cand_k)).fetchall()
    candidates = [dict(r) for r in rows]
    filtered = [c for c in candidates if float(c["score"]) >= threshold]
    if rerank:
        for c in filtered:
            c["rerank_score"] = round(0.75 * float(c["score"]) + 0.25 * lexical_overlap(query, c["text"]), 4)
        filtered.sort(key=lambda c: c["rerank_score"], reverse=True)
    result = filtered[:top_k]
    return {
        "chunks": result,
        "audit": {
            "query": query,
            "filters": {"is_active": True, "tenant_id": tenant, "role": role},
            "index_version": cfg.get("config_version", "unknown"),
            "strategy": scfg.get("strategy", "baseline"),
            "candidates_count": len(candidates),
            "returned_count": len(result),
            "scores": [float(c["score"]) for c in result],
            "chunk_ids": [c["chunk_id"] for c in result],
            "document_ids": [c["document_id"] for c in result],
            "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
        },
    }