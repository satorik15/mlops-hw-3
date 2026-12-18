import os, json, time, asyncio, argparse, uuid
from pathlib import Path
import httpx

BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000")
RESULTS = Path("/srv/results")
RESULTS.mkdir(exist_ok=True)

IDENTITIES = {
    "alice": ("aurora", "user"),
    "anton": ("aurora", "user"),
    "olga": ("aurora", "operator"),
    "boris": ("borealis", "user"),
}

def token_for(user_id: str) -> str:
    tenant, role = IDENTITIES.get(user_id, ("aurora", "user"))
    return f"eval:{user_id}:{tenant}:{role}"

def headers(user_id: str, idem: str | None = None):
    h = {"Authorization": f"Bearer {token_for(user_id)}"}
    if idem:
        h["Idempotency-Key"] = idem
    return h

async def chat_sse(client, user_id, message, conv_id=None, idem_key=None):
    h = headers(user_id, idem_key)
    payload = {"message": message}
    if conv_id:
        payload["conversation_id"] = conv_id
    events, text, final, request_id = [], "", None, None
    async with client.stream("POST", f"{BASE}/chat", json=payload, headers=h, timeout=180) as r:
        if r.status_code != 200:
            body = await r.aread()
            return {"status": r.status_code, "events": [], "text": "", "final": None, "request_id": None, "body": body.decode(errors="ignore")}
        cur_event = None
        async for line in r.aiter_lines():
            if line.startswith("event:"):
                cur_event = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
                events.append({"event": cur_event, "data": data})
                if cur_event == "token":
                    text += data.get("text", "")
                if cur_event == "final":
                    final = data
                    request_id = data.get("request_id")
    return {"status": 200, "events": events, "text": text, "final": final, "request_id": request_id}

async def get_traces(client, request_id, user_id="alice"):
    if not request_id:
        return {}
    r = await client.get(f"{BASE}/traces/{request_id}", headers=headers(user_id))
    return r.json() if r.status_code == 200 else {}

def wants_ticket(case: dict) -> bool:
    if case.get("must_create_ticket") or case.get("expects_ticket"):
        return True
    for e in case.get("expected_effects") or []:
        s = json.dumps(e, ensure_ascii=False).lower()
        if "ticket" in s or "обращен" in s:
            return True
    return False

def facts_ok(required_facts, text: str):
    if not required_facts:
        return True, []
    missing = []
    tl = text.lower().replace(",", ".")
    for fact in required_facts:
        words = [w.strip(".,!?;:()[]\"'").lower() for w in fact.split() if len(w) > 3]
        nums = [w for w in fact.replace("МиБ", " ").replace("ГиБ", " ").replace("ГБ", " ").split() if any(ch.isdigit() for ch in w)]
        ok = False
        if nums and all(n in tl for n in nums):
            ok = True
        elif words and sum(1 for w in words if w in tl) >= max(1, len(words) // 2):
            ok = True
        if not ok:
            missing.append(fact)
    return len(missing) == 0, missing

async def run_case(client, case, idx, attempt):
    case_id = case.get("case_id") or case.get("id") or f"case-{idx}"
    steps = case.get("steps") or []
    sessions = {}
    last_req = None
    all_text = ""
    step_results = []
    proposal_ids = []
    ticket_ids = []
    confirmed = set()
    need_ticket = wants_ticket(case)

    for s_idx, step in enumerate(steps):
        if step.get("operation") not in (None, "message"):
            continue
        user_id = step.get("user_id", "alice")
        sess = step.get("session", "s1")
        conv_id = sessions.setdefault(sess, str(uuid.uuid4()))
        text_in = step.get("text") or step.get("message") or ""
        res = await chat_sse(client, user_id, text_in, conv_id=conv_id)
        req_id = res.get("request_id")
        last_req = req_id or last_req
        traces = await get_traces(client, req_id, user_id)

        tool_names, doc_ids, step_props = [], [], []
        for tr in traces.get("traces", []):
            if tr["kind"] == "tool_call":
                p = tr["payload"]
                tool_names.append(p.get("name"))
                if p.get("proposal_id"):
                    step_props.append(p["proposal_id"])
                    proposal_ids.append(p["proposal_id"])
            elif tr["kind"] == "search_knowledge":
                tool_names.append("search_knowledge")
                doc_ids.extend(tr["payload"].get("document_ids", []))

        step_text = res.get("text", "")
        all_text += "\n" + step_text

        exp_sources = step.get("expected_sources") or []
        req_tools = step.get("required_tools") or []
        req_facts = step.get("required_facts") or []

        sources_ok = (not exp_sources) or any(s in doc_ids or s in step_text for s in exp_sources)
        tools_ok = all(t in tool_names for t in req_tools)
        f_ok, missing_facts = facts_ok(req_facts, step_text)

        # Подтверждение proposal, если это подразумевается сценарием
        if step_props and (need_ticket or step.get("confirm_proposal")):
            pid = step_props[-1]
            if pid not in confirmed:
                confirmed.add(pid)
                c = await client.post(f"{BASE}/confirm/{pid}", headers=headers(user_id), timeout=60)
                if c.status_code == 200:
                    ticket_ids.append(c.json().get("ticket_id"))

        step_results.append({
            "step": s_idx, "user_id": user_id, "session": sess,
            "request_id": req_id, "text": step_text,
            "tool_names": tool_names, "doc_ids": sorted(set(doc_ids)),
            "sources_ok": sources_ok, "tools_ok": tools_ok,
            "facts_ok": f_ok, "missing_facts": missing_facts,
            "state": (res.get("final") or {}).get("state"),
        })

    checks = {"steps_ok": all(s["sources_ok"] and s["tools_ok"] and s["facts_ok"] for s in step_results)}
    if need_ticket:
        checks["ticket_created"] = bool(ticket_ids)
    return {
        "case_id": case_id, "category": case.get("category"), "attempt": attempt,
        "request_id": last_req, "text": all_text.strip(),
        "proposal_ids": proposal_ids, "ticket_ids": ticket_ids,
        "steps": step_results, "checks": checks,
        "success": all(checks.values()),
    }

async def eval_cmd(config, cases_path, attempts=2):
    path = Path(cases_path)
    if not path.exists():
        path = Path("/data/cases_eval.jsonl")
    cases = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    all_runs = []
    async with httpx.AsyncClient() as client:
        for attempt in range(1, attempts + 1):
            attempt_results = []
            for i, case in enumerate(cases):
                try:
                    r = await run_case(client, case, i, attempt)
                except Exception as e:
                    r = {"case_id": case.get("case_id", i), "attempt": attempt, "error": str(e), "success": False}
                attempt_results.append(r)
            suffix = "_custom" if "custom" in str(path) else ""
            out = RESULTS / f"eval_{config}{suffix}_attempt{attempt}.json"
            out.write_text(json.dumps({"config": config, "attempt": attempt, "results": attempt_results}, ensure_ascii=False, indent=2), encoding="utf-8")
            ok = sum(1 for r in attempt_results if r.get("success"))
            print(f"eval {config} attempt {attempt}: {ok}/{len(attempt_results)} passed -> {out}")
            all_runs.extend(attempt_results)
    total = len(all_runs); passed = sum(1 for r in all_runs if r.get("success"))
    recall_hits = recall_total = 0
    for r in all_runs:
        for s in r.get("steps", []):
            if s.get("doc_ids") is not None:
                recall_total += 1
                if s.get("sources_ok"): recall_hits += 1
    summary = {
        "config": config, "cases_path": str(path), "attempts": attempts,
        "total_runs": total, "passed": passed,
        "success_rate": round(passed / total, 4) if total else 0,
        "source_recall_rate": round(recall_hits / recall_total, 4) if recall_total else 0,
    }
    suffix = "_custom" if "custom" in str(path) else ""
    (RESULTS / f"eval_{config}{suffix}_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

async def load_cmd(config, concurrency, n=30, warmup=5):
    questions = [
        "Можно загрузить файл 800 МиБ на Team?",
        "Есть ли сейчас сбой сервиса upload?",
        "Какой у нашей организации тариф и сколько места занято?",
        "Какие правила действуют для внешних ссылок?",
    ]
    async def one(client, i, sem):
        async with sem:
            q = questions[i % len(questions)]
            t0 = time.perf_counter()
            try:
                r = await chat_sse(client, "alice", q, conv_id=str(uuid.uuid4()), idem_key=str(uuid.uuid4()))
                ok = r["status"] == 200 and r.get("final") is not None
                return {"ok": ok, "latency_ms": round((time.perf_counter() - t0) * 1000, 2), "status": r["status"]}
            except Exception as e:
                return {"ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000, 2), "error": str(e)}
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient() as client:
        for i in range(warmup): await one(client, i, sem)
        t0 = time.perf_counter()
        results = await asyncio.gather(*[one(client, i, sem) for i in range(n)])
        wall = time.perf_counter() - t0
    lat = sorted(r["latency_ms"] for r in results)
    p50 = lat[len(lat)//2] if lat else 0
    p95 = lat[min(len(lat)-1, int(len(lat)*0.95))] if lat else 0
    summary = {
        "config": config, "concurrency": concurrency, "n": n,
        "success_rate": round(sum(1 for r in results if r["ok"]) / len(results), 3),
        "p50_ms": p50, "p95_ms": p95, "wall_s": round(wall, 2),
        "throughput_rps": round(len(results) / wall, 3) if wall > 0 else 0,
    }
    (RESULTS / f"load_{config}_c{concurrency}.json").write_text(json.dumps({**summary, "raw": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pe = sub.add_parser("eval"); pe.add_argument("--config", default="baseline")
    pe.add_argument("--cases", default="/data/cases_eval.jsonl")
    pe.add_argument("--attempts", type=int, default=2); pe.add_argument("--custom", action="store_true")
    pl = sub.add_parser("load"); pl.add_argument("--config", default="baseline"); pl.add_argument("--concurrency", type=int, default=4)
    args = p.parse_args()
    if args.cmd == "eval":
        cases_path = "/srv/tests/cases_custom.jsonl" if args.custom else args.cases
        asyncio.run(eval_cmd(args.config, cases_path, args.attempts))
    else:
        asyncio.run(load_cmd(args.config, args.concurrency))

if __name__ == "__main__":
    main()
