import os, json, uuid
from contextlib import contextmanager
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

DSN = os.environ.get("DB_DSN", "postgresql://nimbus:nimbus@postgres:5432/nimbus")
_pool = None

def get_pool():
    global _pool
    if _pool is None:
        _pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=12, open=True, kwargs={"row_factory": dict_row})
    return _pool

@contextmanager
def db():
    with get_pool().connection() as conn:
        yield conn

def init_schema():
    with db() as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            version TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'public',
            tenant_id TEXT,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            title TEXT,
            text TEXT NOT NULL,
            embedding vector(768) NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_emb ON chunks USING hnsw (embedding vector_cosine_ops)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            memory_id UUID PRIMARY KEY,
            user_id TEXT NOT NULL,
            content TEXT NOT NULL,
            version INT NOT NULL DEFAULT 1,
            is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
            embedding vector(768) NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.execute("CREATE TABLE IF NOT EXISTS conversations (conversation_id UUID PRIMARY KEY, user_id TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            message_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            conversation_id UUID NOT NULL,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'completed',
            config_version TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.execute("CREATE TABLE IF NOT EXISTS dialog_locks (conversation_id UUID PRIMARY KEY, locked_until TIMESTAMPTZ NOT NULL)")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_requests (
            idem_key TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            request_id TEXT NOT NULL,
            state TEXT NOT NULL,
            partial_sent BOOLEAN DEFAULT FALSE,
            answer TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS ticket_proposals (
            proposal_id UUID PRIMARY KEY,
            user_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            ticket_id TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            request_id TEXT PRIMARY KEY,
            conversation_id UUID,
            user_id TEXT,
            config_version TEXT,
            model TEXT,
            prompt_version TEXT,
            state TEXT,
            tokens_in INT DEFAULT 0,
            tokens_out INT DEFAULT 0,
            tokens_estimated BOOLEAN DEFAULT FALSE,
            ttft_ms FLOAT,
            total_ms FLOAT,
            retries INT DEFAULT 0,
            cost_usd FLOAT,
            cost_note TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS traces (
            id SERIAL PRIMARY KEY,
            request_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload JSONB NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.commit()

def vec_literal(emb):
    return "[" + ",".join(f"{float(x):.6f}" for x in emb) + "]"

def record_trace(request_id: str, kind: str, payload: dict):
    from nimbus.settings import scrub
    with db() as conn:
        conn.execute("INSERT INTO traces(request_id, kind, payload) VALUES (%s,%s,%s::jsonb)",
                     (request_id, kind, json.dumps(scrub(payload), ensure_ascii=False)))
        conn.commit()

def acquire_dialog_lock(conv_id: str) -> bool:
    with db() as conn:
        row = conn.execute("""
        INSERT INTO dialog_locks(conversation_id, locked_until)
        VALUES (%s, NOW() + interval '120 seconds')
        ON CONFLICT (conversation_id) DO UPDATE SET locked_until = EXCLUDED.locked_until
        WHERE dialog_locks.locked_until < NOW()
        RETURNING conversation_id
        """, (conv_id,)).fetchone()
        conn.commit()
        return bool(row)

def release_dialog_lock(conv_id: str):
    with db() as conn:
        conn.execute("DELETE FROM dialog_locks WHERE conversation_id=%s", (conv_id,))
        conn.commit()