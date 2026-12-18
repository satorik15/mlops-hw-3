import os, json, uuid
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from psycopg_pool import ConnectionPool

app = FastAPI(title="NimbusDesk Domain Service")
STATE_PATH = Path(os.environ.get("SERVICE_STATE_PATH", "/data/service_state.json"))
DSN = os.environ.get("DB_DSN", "postgresql://nimbus:nimbus@postgres:5432/nimbus")
pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=10, open=False)
STATE = {}

@app.on_event("startup")
def startup():
    global STATE
    pool.open()
    with pool.connection() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS domain_tickets (
            ticket_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE NOT NULL,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            service_id TEXT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            status TEXT DEFAULT 'open',
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""")
        conn.commit()
    STATE = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}

def _accounts():
    return STATE.get("accounts") or STATE.get("organizations") or []

def _statuses():
    return STATE.get("service_statuses") or STATE.get("services") or []

def _tickets():
    return STATE.get("tickets") or STATE.get("existing_tickets") or []

class TicketIn(BaseModel):
    title: str
    body: str
    service_id: str | None = None

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "domain",
        "accounts": len(_accounts()),
        "service_statuses": len(_statuses()),
        "identities": len(STATE.get("identities", [])),
        "initial_tickets": len(_tickets()),
    }

@app.get("/account")
def account(x_user_id: str = Header(...), x_tenant_id: str = Header(...), x_role: str = Header("user")):
    for acc in _accounts():
        if acc.get("tenant_id") == x_tenant_id:
            return {"tenant_id": x_tenant_id, "user_id": x_user_id, "role": x_role, "account": acc}
    raise HTTPException(404, f"account for tenant {x_tenant_id} not found")

@app.get("/services/{service_id}/status")
def service_status(service_id: str, region: str | None = None):
    matches = [s for s in _statuses() if s.get("service_id") == service_id]
    if not matches:
        raise HTTPException(404, f"service {service_id} not found")
    if region:
        exact = [s for s in matches if s.get("region") == region]
        if exact:
            matches = exact
    return {"service_id": service_id, "statuses": matches}

@app.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: str, x_user_id: str = Header(...), x_tenant_id: str = Header(...), x_role: str = Header("user")):
    ticket = None
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT ticket_id, tenant_id, user_id, service_id, title, body, status, created_at FROM domain_tickets WHERE ticket_id=%s",
            (ticket_id,)
        ).fetchone()
        if row:
            ticket = dict(zip(["ticket_id", "tenant_id", "user_id", "service_id", "title", "body", "status", "created_at"], row))
    if not ticket:
        for t in _tickets():
            if t.get("ticket_id") == ticket_id or t.get("id") == ticket_id:
                ticket = t
                break
    if not ticket:
        raise HTTPException(404, "ticket not found")
    if ticket.get("tenant_id") != x_tenant_id:
        raise HTTPException(403, "forbidden tenant")
    if x_role != "operator" and ticket.get("user_id") != x_user_id:
        raise HTTPException(403, "forbidden user")
    return ticket

@app.post("/tickets")
def create_ticket(
    body: TicketIn,
    idempotency_key: str = Header(...),
    x_user_id: str = Header(...),
    x_tenant_id: str = Header(...),
    x_role: str = Header("user"),
):
    with pool.connection() as conn:
        existing = conn.execute(
            "SELECT ticket_id, status FROM domain_tickets WHERE idempotency_key=%s",
            (idempotency_key,)
        ).fetchone()
        if existing:
            return {"ticket_id": existing[0], "idempotent_replay": True, "status": existing[1]}
        if body.service_id and not any(s.get("service_id") == body.service_id for s in _statuses()):
            raise HTTPException(400, f"unknown service_id {body.service_id}")
        tid = "tkt-" + uuid.uuid4().hex[:10]
        conn.execute(
            "INSERT INTO domain_tickets(ticket_id, idempotency_key, tenant_id, user_id, service_id, title, body) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (tid, idempotency_key, x_tenant_id, x_user_id, body.service_id, body.title, body.body),
        )
        conn.commit()
        return {"ticket_id": tid, "idempotent_replay": False, "status": "open"}