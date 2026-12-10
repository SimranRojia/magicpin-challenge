"""
Shared helpers for the endpoint test scripts.

Mode is picked by the BOT_URL environment variable:
  * unset  -> tests run in-process against server:app (FastAPI TestClient; needs httpx)
  * set    -> tests run over HTTP against that base URL, e.g. a local uvicorn or the deployed bot

Each test file can be run directly (python tests/test_context.py) or with pytest.
"""
from __future__ import annotations

import json
import os
import sys
import traceback
import uuid
from pathlib import Path
from urllib import error as urlerror, request as urlrequest

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "dataset"
sys.path.insert(0, str(ROOT))

BOT_URL = os.getenv("BOT_URL", "").rstrip("/")


class Resp:
    def __init__(self, status: int, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class HttpClient:
    def __init__(self, base: str):
        self.base = base

    def _do(self, method: str, path: str, body=None) -> Resp:
        data = json.dumps(body).encode() if body is not None else None
        req = urlrequest.Request(self.base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
        try:
            r = urlrequest.urlopen(req, timeout=30)
            return Resp(r.status, json.loads(r.read().decode()))
        except urlerror.HTTPError as e:
            raw = e.read().decode()
            try:
                return Resp(e.code, json.loads(raw))
            except ValueError:
                return Resp(e.code, raw)

    def get(self, path):
        return self._do("GET", path)

    def post(self, path, json=None):  # noqa: A002 - mirror TestClient signature
        return self._do("POST", path, json)


def client():
    """A client with a fresh bot state (teardown is called first)."""
    if BOT_URL:
        c = HttpClient(BOT_URL)
    else:
        from fastapi.testclient import TestClient
        import server
        c = TestClient(server.app)
    c.post("/v1/teardown")
    return c


def uid(prefix: str) -> str:
    """Unique ids so tests don't collide when run against a shared deployed bot."""
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def load_dataset():
    cats = {}
    for f in sorted((DATASET / "categories").glob("*.json")):
        d = json.loads(f.read_text())
        cats[d["slug"]] = d
    merchants = {m["merchant_id"]: m for m in json.loads((DATASET / "merchants_seed.json").read_text())["merchants"]}
    customers = {c["customer_id"]: c for c in json.loads((DATASET / "customers_seed.json").read_text())["customers"]}
    triggers = {t["id"]: t for t in json.loads((DATASET / "triggers_seed.json").read_text())["triggers"]}
    return cats, merchants, customers, triggers


def push(c, scope, cid, payload, version=1):
    return c.post("/v1/context", json={"scope": scope, "context_id": cid, "version": version,
                                       "payload": payload, "delivered_at": "2026-04-26T10:00:00Z"})


def push_all(c):
    cats, merchants, customers, triggers = load_dataset()
    for k, v in cats.items():
        push(c, "category", k, v)
    for k, v in merchants.items():
        push(c, "merchant", k, v)
    for k, v in customers.items():
        push(c, "customer", k, v)
    for k, v in triggers.items():
        push(c, "trigger", k, v)
    return cats, merchants, customers, triggers


def run_module(globs: dict) -> None:
    """Run every test_* function in a module and print PASS/FAIL; exit non-zero on failure."""
    tests = [(n, f) for n, f in globs.items() if n.startswith("test_") and callable(f)]
    failed = 0
    print(f"mode: {'HTTP ' + BOT_URL if BOT_URL else 'in-process (server:app)'}")
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except Exception:
            failed += 1
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
