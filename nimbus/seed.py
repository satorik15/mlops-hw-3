import os, json, asyncio
from pathlib import Path
from nimbus.settings import load_config
from nimbus.storage import init_schema, db, vec_literal
from nimbus.rag import embed, chunk_text

async def seed_knowledge(cfg):
    path = Path(os.environ.get("KNOWLEDGE_PATH", "/data/knowledge.jsonl"))
    if not path.exists():
        print("knowledge file not found:", path)
        return
    docs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_doc = {}
    for d in docs:
        doc_id = d.get("document_id") or d.get("id")
        if not doc_id:
            continue
        by_doc.setdefault(doc_id, []).append(d)

    for doc_id, versions in by_doc.items():
        current = [d for d in versions if str(d.get("status", "")).lower() == "current"]
        if not current:
            with db() as conn:
                conn.execute("UPDATE chunks SET is_active=FALSE WHERE document_id=%s", (doc_id,))
                conn.commit()
            continue
        current.sort(key=lambda d: int(d.get("version", 0)))
        doc = current[-1]
        cur_version = str(doc.get("version", "1"))

        with db() as conn:
            conn.execute("UPDATE chunks SET is_active=FALSE WHERE document_id=%s AND version<>%s", (doc_id, cur_version))
            exists = conn.execute("SELECT COUNT(*) AS c FROM chunks WHERE document_id=%s AND version=%s", (doc_id, cur_version)).fetchone()["c"]
            conn.commit()
        if exists:
            with db() as conn:
                conn.execute("UPDATE chunks SET is_active=TRUE WHERE document_id=%s AND version=%s", (doc_id, cur_version))
                conn.commit()
            print(f"already indexed {doc_id} v{cur_version}")
            continue

        text = doc.get("text") or doc.get("content") or doc.get("body") or ""
        title = doc.get("title") or doc.get("name") or doc_id
        scope = doc.get("scope", "public")
        tenant_id = doc.get("tenant_id")
        chunks = chunk_text(text)
        if not chunks:
            continue
        embs = await embed(chunks, cfg)
        with db() as conn:
            for i, (ch, emb) in enumerate(zip(chunks, embs)):
                cid = f"{doc_id}:{cur_version}:{i}"
                conn.execute("""
                    INSERT INTO chunks(chunk_id, document_id, version, scope, tenant_id, is_active, title, text, embedding)
                    VALUES (%s,%s,%s,%s,%s,TRUE,%s,%s,%s::vector)
                    ON CONFLICT (chunk_id) DO UPDATE SET is_active=TRUE
                """, (cid, doc_id, cur_version, scope, tenant_id, title, ch, vec_literal(emb)))
            conn.commit()
        print(f"indexed {doc_id} v{cur_version}: {len(chunks)} chunks")

async def main():
    init_schema()
    cfg = load_config()
    await seed_knowledge(cfg)
    print("seed done")

if __name__ == "__main__":
    asyncio.run(main())