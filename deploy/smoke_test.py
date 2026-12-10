"""Check a deployed bot: python smoke_test.py https://your-bot.example.com
Uses only the standard library. Fails if any call errors or takes over 30 s."""
import json, sys, time, urllib.request

BASE = sys.argv[1].rstrip("/")

def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=30) as r:
        out = json.loads(r.read() or b"{}")
        print(f"{method} {path} -> {r.status} in {time.time()-t:.2f}s: {json.dumps(out)[:200]}")
        return out

ok = True
for m, p, b in [
    ("GET", "/v1/healthz", None),
    ("GET", "/v1/metadata", None),
    ("POST", "/v1/context", {"scope": "category", "context_id": "smoke_test", "version": 1,
                             "payload": {"slug": "smoke_test"}, "delivered_at": "2026-01-01T00:00:00Z"}),
    ("POST", "/v1/tick", {"now": "2026-01-01T00:00:00Z", "available_triggers": []}),
    ("POST", "/v1/reply", {"conversation_id": "smoke_conv", "merchant_id": None, "customer_id": None,
                           "from_role": "merchant", "message": "hi", "received_at": "2026-01-01T00:00:00Z",
                           "turn_number": 1}),
]:
    try:
        call(m, p, b)
    except Exception as e:
        ok = False
        print(f"{m} {p} FAILED: {e}")
print("ALL OK" if ok else "SOME CHECKS FAILED")
sys.exit(0 if ok else 1)
