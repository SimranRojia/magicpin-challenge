"""
flow_bridge.py — the thin interface between the HTTP layer (server.py) and the bot flow.

The flow lives in two modules owned by the flow work:
  bot.compose(category, merchant, trigger, customer=None) -> dict | None
  conversation_handlers.respond(state, merchant_message) -> dict

This bridge:
  * imports them lazily (and retries the import if it failed earlier, so the
    server picks them up once the files exist),
  * normalises / validates their output so the HTTP layer always returns
    well-formed JSON,
  * falls back to a small deterministic composer/responder if the flow is
    missing or raises.
"""
from __future__ import annotations

import importlib
import logging
import re
import time
import traceback
from typing import Any, Optional

log = logging.getLogger("flow_bridge")

_modules: dict[str, Any] = {}
_failed_at: dict[str, float] = {}
RETRY_IMPORT_S = 5.0


def _load(name: str):
    mod = _modules.get(name)
    if mod is not None:
        return mod
    last = _failed_at.get(name)
    if last is not None and time.time() - last < RETRY_IMPORT_S:
        return None
    try:
        mod = importlib.import_module(name)
        _modules[name] = mod
        if last is not None:
            log.warning("%s is now available; using the real flow", name)
        return mod
    except Exception as e:  # missing file or an error inside the flow module
        if last is None:
            log.warning("could not import %s (%s); using the built-in fallback until it loads", name, e)
        _failed_at[name] = time.time()
        return None


def flow_status() -> dict:
    """Which parts of the flow are live (used by /v1/metadata and tests)."""
    bot = _load("bot")
    ch = _load("conversation_handlers")
    return {
        "compose": "bot.compose" if bot is not None and hasattr(bot, "compose") else "fallback",
        "respond": "conversation_handlers.respond" if ch is not None and hasattr(ch, "respond") else "fallback",
    }


# --------------------------------------------------------------------------- #
# compose
# --------------------------------------------------------------------------- #

VALID_SEND_AS = {"vera", "merchant_on_behalf"}


def compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict]) -> Optional[dict]:
    """Return a normalised composed message, or None to skip this trigger."""
    out = None
    bot = _load("bot")
    if bot is not None and hasattr(bot, "compose"):
        try:
            out = bot.compose(category, merchant, trigger, customer)
            if out is None:
                return None  # flow decided nothing is worth sending
        except Exception:
            log.error("bot.compose raised, using fallback:\n%s", traceback.format_exc())
            out = None
    if not isinstance(out, dict) or not str(out.get("body") or "").strip():
        out = _fallback_compose(category, merchant, trigger, customer)
        if out is None:
            return None
    return _normalise_composed(out, merchant, trigger, customer)


def _normalise_composed(out: dict, merchant: dict, trigger: dict, customer: Optional[dict]) -> dict:
    send_as = out.get("send_as")
    if send_as not in VALID_SEND_AS:
        send_as = "merchant_on_behalf" if customer else "vera"
    params = out.get("template_params")
    if not isinstance(params, list):
        params = [_salutation(merchant, customer)]
    return {
        "body": str(out["body"]).strip(),
        "cta": str(out.get("cta") or "open_ended"),
        "send_as": send_as,
        "suppression_key": str(out.get("suppression_key") or trigger.get("suppression_key") or trigger.get("id", "")),
        "rationale": str(out.get("rationale") or f"Composed for trigger {trigger.get('kind')}"),
        "template_name": str(out.get("template_name") or f"{send_as}_{trigger.get('kind', 'generic')}_v1"),
        "template_params": [str(p) for p in params],
    }


def _salutation(merchant: dict, customer: Optional[dict]) -> str:
    if customer:
        return (customer.get("identity") or {}).get("name") or "there"
    ident = merchant.get("identity") or {}
    first = ident.get("owner_first_name")
    if first and merchant.get("category_slug") == "dentists":
        return f"Dr. {first}"
    return first or ident.get("name") or "there"


def _fallback_compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict]) -> Optional[dict]:
    """Minimal, deterministic, fact-anchored message. Only used if the flow is unavailable."""
    if not merchant:
        return None
    ident = merchant.get("identity") or {}
    name = _salutation(merchant, customer)
    kind = str(trigger.get("kind", "update")).replace("_", " ")
    payload = trigger.get("payload") or {}

    if customer:
        mname = ident.get("name", "our team")
        slots = payload.get("available_slots") or []
        slot_txt = " or ".join(s.get("label", "") for s in slots[:2] if s.get("label"))
        offer = next((o["title"] for o in merchant.get("offers", []) if o.get("status") == "active"), None)
        body = f"Hi {name}, {mname} here. A quick note about your {kind}."
        if offer:
            body += f" {offer} is available."
        body += f" Slots open: {slot_txt}. Reply 1 or 2 to book." if slot_txt else " Reply YES and we'll set up a time."
        return {"body": body, "cta": "binary_yes_no", "send_as": "merchant_on_behalf",
                "rationale": f"Fallback customer-facing {kind} message with merchant's active offer."}

    perf = merchant.get("performance") or {}
    fact = ""
    item_id = payload.get("top_item_id")
    if item_id:
        item = next((d for d in (category or {}).get("digest", []) if d.get("id") == item_id), None)
        if item:
            fact = f"{item.get('title')} ({item.get('source')})."
    if not fact and perf.get("views") is not None:
        fact = f"Your profile had {perf.get('views')} views and {perf.get('calls', 0)} calls in the last {perf.get('window_days', 30)} days."
    body = f"{name}, quick one on {kind}. {fact} Want me to draft the next step for you? Reply YES."
    return {"body": body.replace("  ", " "), "cta": "binary_yes_no", "send_as": "vera",
            "rationale": f"Fallback merchant-facing {kind} message anchored on context data."}


# --------------------------------------------------------------------------- #
# respond
# --------------------------------------------------------------------------- #

VALID_ACTIONS = {"send", "wait", "end"}


def respond(state: dict, message: str) -> dict:
    out = None
    ch = _load("conversation_handlers")
    if ch is not None and hasattr(ch, "respond"):
        try:
            out = ch.respond(state, message)
        except Exception:
            log.error("conversation_handlers.respond raised, using fallback:\n%s", traceback.format_exc())
            out = None
    if not _valid_reply(out):
        out = _fallback_respond(state, message)
    return _normalise_reply(out)


def _valid_reply(out: Any) -> bool:
    if not isinstance(out, dict) or out.get("action") not in VALID_ACTIONS:
        return False
    if out["action"] == "send" and not str(out.get("body") or "").strip():
        return False
    return True


def _normalise_reply(out: dict) -> dict:
    action = out["action"]
    res: dict[str, Any] = {"action": action, "rationale": str(out.get("rationale") or action)}
    if action == "send":
        res["body"] = str(out["body"]).strip()
        res["cta"] = str(out.get("cta") or "open_ended")
    elif action == "wait":
        try:
            res["wait_seconds"] = max(1, int(out.get("wait_seconds") or 1800))
        except (TypeError, ValueError):
            res["wait_seconds"] = 1800
    return res


OPT_OUT_RE = re.compile(
    r"\b(stop|unsubscribe|not interested|don'?t (message|text|contact)|no more|band karo|mat bhejo|"
    r"spam|useless|leave me alone|bother(ing)?)\b", re.I)
AUTO_REPLY_RE = re.compile(
    r"(thank you for (contacting|reaching|your message)|our team will (respond|get back)|"
    r"will (respond|reply|get back) (to you )?(shortly|soon)|automated (assistant|message|reply)|"
    r"we are currently (closed|unavailable)|jaankari ke liye.*shukriya)", re.I)
COMMIT_RE = re.compile(
    r"\b(yes|haan|ha+n?ji|ok(ay)?|sure|go ahead|let'?s do it|lets do it|do it|chalo|kar do|confirm|send it|please send|proceed)\b",
    re.I)


def is_opt_out(msg: str) -> bool:
    return bool(OPT_OUT_RE.search(msg or ""))


def is_auto_reply(msg: str) -> bool:
    return bool(AUTO_REPLY_RE.search(msg or ""))


def _fallback_respond(state: dict, message: str) -> dict:
    if is_opt_out(message):
        return {"action": "end", "rationale": "Merchant opted out; closing politely without further sends."}
    if is_auto_reply(message):
        return {"action": "wait", "wait_seconds": 14400,
                "rationale": "Canned WhatsApp Business auto-reply detected; backing off 4h for the owner."}
    if COMMIT_RE.search(message or ""):
        return {"action": "send", "cta": "binary_confirm_cancel",
                "body": "Great, starting now. I'm drafting it and will share the draft here for a final look. Reply CONFIRM to go live once you've seen it.",
                "rationale": "Explicit commitment detected; switching straight to action mode."}
    return {"action": "send", "cta": "open_ended",
            "body": "Noted, thanks. I'll keep this to what helps your listing. Should I prepare the draft for you to review?",
            "rationale": "Neutral reply; acknowledging and offering one low-friction next step."}
