import argparse
import json
import sys
import httpx

BASE = "http://localhost:8000"


def main():
    p = argparse.ArgumentParser(description="NimbusDesk CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("chat", help="Отправить сообщение агенту (SSE)")
    pc.add_argument("message")
    pc.add_argument("--token", default="alice-token-abc123")
    pc.add_argument("--conversation", default=None)
    pc.add_argument("--idem", default=None)

    pf = sub.add_parser("confirm", help="Подтвердить предложение обращения")
    pf.add_argument("proposal_id")
    pf.add_argument("--token", default="alice-token-abc123")

    pm = sub.add_parser("memory", help="Управление памятью")
    pm.add_argument("action", choices=["save", "search", "delete"])
    pm.add_argument("arg")
    pm.add_argument("--token", default="alice-token-abc123")

    pt = sub.add_parser("ticket", help="Посмотреть обращение")
    pt.add_argument("ticket_id")
    pt.add_argument("--token", default="alice-token-abc123")

    args = p.parse_args()
    h = {"Authorization": f"Bearer {args.token}"}

    if args.cmd == "chat":
        if args.idem:
            h["Idempotency-Key"] = args.idem
        payload = {"message": args.message}
        if args.conversation:
            payload["conversation_id"] = args.conversation

        with httpx.stream("POST", f"{BASE}/chat", json=payload, headers=h, timeout=180) as r:
            if r.status_code != 200:
                print(r.status_code, r.read().decode(errors="ignore"), file=sys.stderr)
                sys.exit(1)
            cur = None
            for line in r.iter_lines():
                if line.startswith("event:"):
                    cur = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if cur == "token":
                        print(data.get("text", ""), end="", flush=True)
                    elif cur == "tool":
                        print(f"\n[tool] {data}", file=sys.stderr)
                    elif cur == "status":
                        print(f"\n[status] {data}", file=sys.stderr)
                    elif cur == "error":
                        print(f"\n[error] {data}", file=sys.stderr)
                    elif cur == "final":
                        print(f"\n[final] state={data.get('state')} request_id={data.get('request_id')}")

    elif args.cmd == "confirm":
        r = httpx.post(f"{BASE}/confirm/{args.proposal_id}", headers=h, timeout=60)
        print(r.status_code, r.text)

    elif args.cmd == "memory":
        if args.action == "save":
            r = httpx.post(f"{BASE}/memory", json={"content": args.arg}, headers=h, timeout=60)
        elif args.action == "search":
            r = httpx.get(f"{BASE}/memory/search", params={"q": args.arg}, headers=h, timeout=60)
        else:
            r = httpx.delete(f"{BASE}/memory/{args.arg}", headers=h, timeout=60)
        print(r.status_code, r.text)

    elif args.cmd == "ticket":
        r = httpx.get(f"{BASE}/ticket/{args.ticket_id}", headers=h, timeout=60)
        print(r.status_code, r.text)


if __name__ == "__main__":
    main()