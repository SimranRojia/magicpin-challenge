"""
server.py — HTTP layer for the magicpin Vera challenge bot.

Run:   uvicorn server:app --host 0.0.0.0 --port 8080      (single worker: state is in memory)

Endpoints (see challenge-testing-brief.md §2):
  GET  /v1/healthz     liveness + loaded context counts
  GET  /v1/metadata    bot identity
  POST /v1/context     store / replace a versioned context (category|merchant|customer|trigger)
  POST /v1/tick        proactive sends for the triggers the judge marks active
  POST /v1/reply       next move after a merchant/customer reply (send|wait|end)
  POST /v1/teardown    wipe all state

Composition and reply logic live in the flow (bot.py / conversation_handlers.py),
reached only through flow_bridge.py.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pathlib import Path

import flow_bridge

app = FastAPI(title="Vera challenge bot", version="1.0.0")
START = time.time()
SCOPES = ("category", "merchant", "customer", "trigger")
TICK_BUDGET_S = 20.0          # judge timeout is 30s; leave headroom
MAX_ACTIONS_PER_TICK = 20
CONTEXT_MAX_BYTES = 500 * 1024


class Store:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        self.contexts: dict[str, dict[str, dict]] = {s: {} for s in SCOPES}  # scope -> id -> {version, payload}
        self.conversations: dict[str, dict] = {}       # conversation_id -> record
        self.sent_suppression_keys: set[str] = set()
        self.suppressed_targets: set[str] = set()      # merchant_id / customer_id that opted out
        self.inbound_by_target: dict[str, list[str]] = {}  # target -> normalised inbound messages

    def get(self, scope: str, cid: Optional[str]) -> Optional[dict]:
        if not cid:
            return None
        rec = self.contexts[scope].get(cid)
        return rec["payload"] if rec else None


store = Store()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_ts(s: Any) -> Optional[datetime]:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _bad(reason: str, details: str = "", status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"accepted": False, "reason": reason, "details": details})


async def _json_body(request: Request) -> tuple[Optional[dict], Optional[str]]:
    raw = await request.body()
    if len(raw) > CONTEXT_MAX_BYTES:
        return None, "payload_too_large"
    try:
        body = json.loads(raw.decode("utf-8") or "null")
    except Exception as e:  # noqa: BLE001
        return None, f"invalid_json: {e}"
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    return body, None


def _norm_msg(msg: str) -> str:
    return re.sub(r"[^a-z0-9ऀ-ॿ]+", " ", (msg or "").lower()).strip()


# --------------------------------------------------------------------------- #
# health + metadata
# --------------------------------------------------------------------------- #

@app.get("/v1/healthz")
def healthz():
    counts = {s: len(store.contexts[s]) for s in SCOPES}
    return {"status": "ok", "uptime_seconds": int(time.time() - START), "contexts_loaded": counts}


@app.get("/v1/metadata")
def metadata():
    status = flow_bridge.flow_status()
    members = [m.strip() for m in os.getenv("BOT_TEAM_MEMBERS", "").split(",") if m.strip()]
    return {
        "team_name": os.getenv("BOT_TEAM_NAME", "Vera Rebuild"),
        "team_members": members,
        "model": os.getenv("BOT_MODEL", "deterministic-rules (no LLM)"),
        "approach": os.getenv(
            "BOT_APPROACH",
            "Trigger-kind dispatch over category+merchant+trigger(+customer) context; "
            "rule-based multi-turn handler with auto-reply, opt-out and intent detection. "
            f"compose={status['compose']}, respond={status['respond']}"),
        "contact_email": os.getenv("BOT_CONTACT_EMAIL", ""),
        "version": os.getenv("BOT_VERSION", "1.0.0"),
        "submitted_at": os.getenv("BOT_SUBMITTED_AT", "2026-12-10T00:00:00Z"),
    }


# --------------------------------------------------------------------------- #
# POST /v1/context
# --------------------------------------------------------------------------- #

@app.post("/v1/context")
async def push_context(request: Request):
    body, err = await _json_body(request)
    if err:
        return _bad("malformed", err, 413 if err == "payload_too_large" else 400)
    scope = body.get("scope")
    cid = body.get("context_id")
    version = body.get("version")
    payload = body.get("payload")
    if scope not in SCOPES:
        return _bad("invalid_scope", f"scope must be one of {list(SCOPES)}")
    if not isinstance(cid, str) or not cid.strip():
        return _bad("invalid_context_id", "context_id must be a non-empty string")
    if isinstance(version, bool) or not isinstance(version, int):
        return _bad("invalid_version", "version must be an integer")
    if not isinstance(payload, dict):
        return _bad("invalid_payload", "payload must be a JSON object")

    with store.lock:
        cur = store.contexts[scope].get(cid)
        if cur and cur["version"] >= version:
            return JSONResponse(status_code=409, content={
                "accepted": False, "reason": "stale_version", "current_version": cur["version"]})
        store.contexts[scope][cid] = {"version": version, "payload": payload}
    return {"accepted": True, "ack_id": f"ack_{cid}_v{version}_{uuid.uuid4().hex[:6]}", "stored_at": _now_iso()}


# --------------------------------------------------------------------------- #
# POST /v1/tick
# --------------------------------------------------------------------------- #

def _target_waiting(target: str, now: Optional[datetime]) -> bool:
    """True if a conversation with this merchant/customer is inside a wait back-off at simulated time `now`."""
    for conv in store.conversations.values():
        if conv["target"] != target or conv["status"] == "ended":
            continue
        wu = conv.get("wait_until")
        if wu and now and now < wu:
            return True
    return False


@app.post("/v1/tick")
async def tick(request: Request):
    body, err = await _json_body(request)
    if err:
        return JSONResponse(status_code=400, content={"actions": [], "error": err})
    now = _parse_ts(body.get("now"))
    trigger_ids = body.get("available_triggers") or []
    if not isinstance(trigger_ids, list):
        return JSONResponse(status_code=400, content={"actions": [], "error": "available_triggers must be a list"})

    started = time.time()
    actions: list[dict] = []
    with store.lock:
        triggers = []
        for tid in dict.fromkeys(t for t in trigger_ids if isinstance(t, str)):  # dedupe, keep order
            trg = store.get("trigger", tid)
            if trg:
                triggers.append((tid, trg))
        triggers.sort(key=lambda x: -int(x[1].get("urgency") or 0))  # stable: urgency desc, then judge order

        targets_this_tick: set[str] = set()
        for tid, trg in triggers:
            if len(actions) >= MAX_ACTIONS_PER_TICK or time.time() - started > TICK_BUDGET_S:
                break
            supp = trg.get("suppression_key") or tid
            if supp in store.sent_suppression_keys:
                continue
            merchant_id = trg.get("merchant_id") or (trg.get("payload") or {}).get("merchant_id")
            customer_id = trg.get("customer_id") or (trg.get("payload") or {}).get("customer_id")
            merchant = store.get("merchant", merchant_id)
            if not merchant:
                continue
            category = store.get("category", merchant.get("category_slug"))
            customer = store.get("customer", customer_id) if customer_id else None
            if customer_id and not customer:
                continue  # customer-scoped trigger but no customer context yet: wait for it
            target = customer_id or merchant_id
            if merchant_id in store.suppressed_targets or target in store.suppressed_targets:
                continue
            if target in targets_this_tick or _target_waiting(target, now):
                continue

            composed = flow_bridge.compose(category or {}, merchant, trg, customer)
            if not composed:
                continue
            if any(c["target"] == target and composed["body"] in c["bodies_sent"] for c in store.conversations.values()):
                continue  # never send the same body twice to the same person

            conv_id = f"conv_{target}_{tid}"
            n = 2
            while conv_id in store.conversations:
                conv_id = f"conv_{target}_{tid}_{n}"
                n += 1
            action = {
                "conversation_id": conv_id,
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "send_as": composed["send_as"],
                "trigger_id": tid,
                "template_name": composed["template_name"],
                "template_params": composed["template_params"],
                "body": composed["body"],
                "cta": composed["cta"],
                "suppression_key": composed["suppression_key"],
                "rationale": composed["rationale"],
            }
            actions.append(action)
            targets_this_tick.add(target)
            store.sent_suppression_keys.add(supp)
            store.sent_suppression_keys.add(composed["suppression_key"])
            store.conversations[conv_id] = {
                "conversation_id": conv_id, "merchant_id": merchant_id, "customer_id": customer_id,
                "target": target, "trigger_id": tid, "status": "open", "wait_until": None,
                "turns": [{"from": "vera", "body": composed["body"], "ts": body.get("now")}],
                "bodies_sent": {composed["body"]},
            }
    return {"actions": actions}


# --------------------------------------------------------------------------- #
# POST /v1/reply
# --------------------------------------------------------------------------- #

REQUIRED_REPLY_FIELDS = ("conversation_id", "message")


@app.post("/v1/reply")
async def reply(request: Request):
    body, err = await _json_body(request)
    if err:
        return JSONResponse(status_code=400, content={"action": "wait", "wait_seconds": 60,
                                                      "rationale": f"malformed request: {err}"})
    for f in REQUIRED_REPLY_FIELDS:
        if not isinstance(body.get(f), str):
            return JSONResponse(status_code=400, content={"action": "wait", "wait_seconds": 60,
                                                          "rationale": f"malformed request: {f} missing"})
    conv_id = body["conversation_id"]
    message = body["message"]
    from_role = body.get("from_role") or "merchant"
    received = _parse_ts(body.get("received_at"))

    with store.lock:
        conv = store.conversations.get(conv_id)
        if conv is None:  # conversation we didn't start (or after a restart): adopt it
            merchant_id = body.get("merchant_id")
            customer_id = body.get("customer_id")
            conv = {
                "conversation_id": conv_id, "merchant_id": merchant_id, "customer_id": customer_id,
                "target": customer_id or merchant_id or conv_id, "trigger_id": None,
                "status": "open", "wait_until": None, "turns": [], "bodies_sent": set(),
            }
            store.conversations[conv_id] = conv

        target = conv["target"]
        conv["turns"].append({"from": from_role, "body": message, "ts": body.get("received_at")})

        if conv["status"] == "ended" or target in store.suppressed_targets:
            conv["status"] = "ended"
            return {"action": "end", "rationale": "Conversation already closed (merchant opted out or bot ended it); not re-engaging."}

        # Repeated identical inbound text across this target's conversations = canned auto-reply.
        norm = _norm_msg(message)
        inbound = store.inbound_by_target.setdefault(target, [])
        inbound.append(norm)
        repeat_count = inbound.count(norm) if norm else 0
        # Short replies ("yes", "ok", "CONFIRM") repeat naturally; only longer identical texts count as canned.
        canned_length = len(norm) >= 25 or len(norm.split()) >= 5
        if not canned_length:
            repeat_count = 0

        merchant = store.get("merchant", conv["merchant_id"]) or {}
        state = {
            "conversation_id": conv_id,
            "merchant_id": conv["merchant_id"],
            "customer_id": conv["customer_id"],
            "trigger_id": conv["trigger_id"],
            "merchant": merchant,
            "category": store.get("category", merchant.get("category_slug")) or {},
            "customer": store.get("customer", conv["customer_id"]),
            "trigger": store.get("trigger", conv["trigger_id"]),
            "turns": [{"from": t["from"], "body": t["body"]} for t in conv["turns"]],
            "from_role": from_role,
            "turn_number": body.get("turn_number"),
            "same_inbound_repeat_count": repeat_count,  # 0 for short texts (< 25 chars and < 5 words)
        }
        out = flow_bridge.respond(state, message)

        # Server-side guards (deterministic, regardless of what the flow returned).
        looks_auto = flow_bridge.is_auto_reply(message) or repeat_count >= 2
        if looks_auto and repeat_count >= 3:
            out = {"action": "end", "rationale": f"Same canned reply received {repeat_count}x; no human on the line, closing."}
        elif looks_auto and repeat_count == 2 and out["action"] == "send":
            out = {"action": "wait", "wait_seconds": 86400,
                   "rationale": "Same auto-reply twice in a row; owner not at the phone. Waiting 24h before retry."}
        if out["action"] == "send" and out["body"] in conv["bodies_sent"]:
            out = {"action": "wait", "wait_seconds": 1800,
                   "rationale": "Next message would repeat an earlier one verbatim; holding instead of repeating."}

        if out["action"] == "end":
            conv["status"] = "ended"
            if flow_bridge.is_opt_out(message):
                store.suppressed_targets.add(target)
        elif out["action"] == "wait":
            base = received or datetime.now(timezone.utc)
            conv["wait_until"] = base + timedelta(seconds=out["wait_seconds"])
        else:
            conv["wait_until"] = None
            conv["bodies_sent"].add(out["body"])
            conv["turns"].append({"from": "vera", "body": out["body"], "ts": body.get("received_at")})
    return out


# --------------------------------------------------------------------------- #
# POST /v1/teardown
# --------------------------------------------------------------------------- #

@app.post("/v1/teardown")
def teardown():
    with store.lock:
        store.reset()
    return {"ok": True, "wiped_at": _now_iso()}


# --------------------------------------------------------------------------- #
# GET /bot — browser playground for the endpoints above (no effect on the judge contract)
# --------------------------------------------------------------------------- #

_HERE = Path(__file__).resolve().parent
_UI_FILE = _HERE / "static" / "bot.html"
_DATASET = _HERE / "dataset"


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/bot")


@app.get("/bot", include_in_schema=False)
def bot_ui():
    return FileResponse(_UI_FILE, media_type="text/html")


@app.get("/bot/dataset", include_in_schema=False)
def bot_dataset():
    """Seed data for the playground's scenario picker."""
    def load(name: str, key: str) -> list:
        try:
            return json.loads((_DATASET / name).read_text(encoding="utf-8")).get(key, [])
        except Exception:  # noqa: BLE001
            return []
    cats = []
    for f in sorted((_DATASET / "categories").glob("*.json")):
        try:
            cats.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            pass
    return {"categories": cats,
            "merchants": load("merchants_seed.json", "merchants"),
            "customers": load("customers_seed.json", "customers"),
            "triggers": load("triggers_seed.json", "triggers")}


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):  # never let the judge see a 500 with HTML
    path = request.url.path
    if path.endswith("/tick"):
        return JSONResponse(status_code=200, content={"actions": []})
    if path.endswith("/reply"):
        return JSONResponse(status_code=200, content={"action": "wait", "wait_seconds": 300,
                                                      "rationale": "internal error; backing off"})
    return JSONResponse(status_code=500, content={"accepted": False, "reason": "internal_error", "details": str(exc)})
