"""
conversation_handlers.py: deterministic multi-turn reply policy for Vera.

    respond(state, merchant_message) -> {action: send|wait|end, body?, cta?, wait_seconds?, rationale}

`state` (built by server.py) carries: conversation_id, merchant_id, customer_id, trigger_id,
merchant, category, customer, trigger, turns ([{from, body}], the current inbound message is
the last turn), from_role, turn_number, same_inbound_repeat_count (same text from this target
across conversations).

Order of checks (first match wins):
  1. turn cap            → end (never more than MAX_BOT_TURNS sends in one conversation)
  2. explicit opt-out    → end
  3. hostile, no stop    → one apology with an opt-out path, then end if it continues
  4. auto-reply          → 1st: one nudge for the owner, 2nd: wait 24h, 3rd+: end
  5. off-topic ask       → polite decline + redirect to the open thread
  6. "busy / later"      → wait
  7. customer booking    → confirm the slot they picked
  8. commitment ("yes")  → ACTION MODE: deliver the artifact now (bot.next_step), no more questions
  9. confirm after draft → close the loop (done + what happens next)
 10. soft no / thanks    → graceful close
 11. question            → answer with what we actually know (or say we'll check), keep the one CTA
 12. anything else       → treat as information, move to the concrete next step

Language is detected per turn: a Hindi/Hinglish message gets a Hinglish reply, a clear English
message gets English, otherwise the merchant's profile preference applies.
"""
from __future__ import annotations

import re
from typing import Any, Optional

import bot

MAX_BOT_TURNS = 6

# --------------------------------------------------------------------------- #
# classifiers
# --------------------------------------------------------------------------- #

OPT_OUT = re.compile(
    r"\b(stop( messaging| sending| texting| this)?|unsubscribe|not interested|no interest|"
    r"don'?t (message|text|contact|send)|do not (message|text|contact|send)|no more (messages|msgs)|"
    r"remove me|leave me alone|block(ing)? you|band karo|mat bhejo|message mat|nahi chahiye|"
    r"interest nahi|mujhe nahi chahiye)\b", re.I)
HOSTILE = re.compile(
    r"\b(useless|spam(mer)?|bakwas|bakwaas|nonsense|stupid|idiot|irritat\w*|annoying|bothering|"
    r"fraud|scam|pagal|chutiya|bewakoof|faltu|waste of time|get lost|shut up|hate)\b", re.I)
AUTO_REPLY = re.compile(
    r"(thank you for (contacting|reaching|your message|messaging)|thanks for (contacting|reaching)|"
    r"our team will (respond|get back|contact|reach)|will (respond|reply|get back)( to you)? (shortly|soon|asap)|"
    r"automated (assistant|message|reply|response)|auto[- ]?reply|we are (currently )?(closed|unavailable|away)|"
    r"outside (our )?(business|working) hours|business hours are|"
    r"jaankari ke liye.*shukriya|team tak pahuncha|aapka message mil gaya)", re.I)
OFF_TOPIC = re.compile(
    r"\b(gst|income tax|itr|tax filing|tds|loan|emi|insurance|ca\b|chartered accountant|lawyer|legal notice|"
    r"court|visa|passport|electricity bill|aadhaar|pan card|stock market|crypto|shares)\b", re.I)
LATER = re.compile(
    r"\b(busy|later|baad mein|baad me|abhi nahi|not now|call later|tomorrow|kal baat|in a meeting|driving|"
    r"give me (some )?time|thoda time|next week|after some time)\b", re.I)
COMMIT = re.compile(
    r"\b(yes|yes please|yeah|yep|haan|haa|han ji|haan ji|ji haan|ok+|okay|sure|go ahead|let'?s do it|lets do it|do it|"
    r"chalo|kar do|kardo|karo|bhej do|bhejo|send( it| me| the)?|please do|proceed|start|done|chalega|theek hai|thik hai|"
    r"sounds good|great|perfect|agreed|i want to join|join karna|judna)\b", re.I)
CONFIRM = re.compile(r"\b(confirm(ed)?|publish|go live|post it|send it|dispatch)\b", re.I)
SOFT_NO = re.compile(r"^\s*(no|nope|nah|nahi|nahin|na|no thanks|not needed|not required|already (done|have)|"
                     r"zaroorat nahi|no need)\b", re.I)
THANKS = re.compile(r"^\s*(ok(ay)?\s*)?(thanks|thank you|thx|ty|dhanyavaad|dhanyawad|shukriya)\W*$", re.I)
QUESTION = re.compile(r"\?|\b(how|what|why|when|which|kitna|kitne|kya|kaise|kab|kaun|price|cost|charge|fees?|rate)\b", re.I)
PRICE_Q = re.compile(r"\b(price|cost|charges?|fees?|kitna|kitne|rate|paisa|paise|amount|how much)\b", re.I)
HINDI = re.compile(
    r"[ऀ-ॿ]|\b(hai|hain|haan|nahi|nahin|kya|kaise|karo|kar do|kardo|mujhe|mera|meri|aap|aapka|"
    r"bhej|chahiye|theek|thik|accha|achha|abhi|kal|baad|kitna|batao|bataiye|ji|yaar|bhai)\b", re.I)
NEGATION = re.compile(r"\b(mat karo|mat bhejo|don'?t|do not|not now|nahi|nahin|no need)\b", re.I)
SLOT_PICK = re.compile(r"^\s*([1-3])\s*$|\b(mon|tue|wed|thu|fri|sat|sun)\w*\b", re.I)

APOLOGY_MARK = "won't message"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", (s or "").lower())).strip()


def _lang_hi(msg: str, default_hi: bool) -> bool:
    if HINDI.search(msg or ""):
        return True
    words = re.findall(r"[A-Za-z]+", msg or "")
    if len(words) >= 3:
        return False
    return default_hi


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _ctx(state: dict, msg: str) -> bot.Ctx:
    trig = state.get("trigger") or {}
    ctx = bot.build_ctx(state.get("category") or {}, state.get("merchant") or {}, trig, state.get("customer"))
    ctx.hi = _lang_hi(msg, ctx.hi)
    return ctx


def _send(body: str, cta: str, rationale: str, prior: list[str]) -> dict:
    body = body.strip()
    if body in prior:  # never repeat ourselves verbatim
        body = body + " (Just reply here whenever suits you.)"
    return {"action": "send", "body": body, "cta": cta, "rationale": rationale}


def _topic(ctx: bot.Ctx) -> str:
    """Short name of what this conversation is about, for redirects."""
    k = ctx.kind
    p = ctx.p
    if k in ("research_digest", "regulation_change", "cde_opportunity", "supply_alert"):
        item = ctx.digest_item(p.get("top_item_id"), p.get("digest_item_id"), p.get("alert_id"))
        if item:
            return item.get("title", "").split(" — ")[0][:70]
    if k == "renewal_due":
        return "your plan renewal"
    if k == "active_planning_intent":
        return bot.human(p.get("intent_topic") or "the plan")
    if k == "ipl_match_today":
        return "tonight's match promo"
    if k == "competitor_opened" and p.get("competitor_name"):
        return f"the {p['competitor_name']} response post"
    named = {"milestone_reached": "the review push", "winback_eligible": "reactivating your profile",
             "dormant_with_vera": "the idea I shared", "perf_dip": "fixing this week's dip", "perf_spike": "the follow-up post",
             "seasonal_perf_dip": "the member challenge", "review_theme_emerged": "the review replies",
             "curious_ask_due": "this week's post", "festival_upcoming": "the festive offer",
             "gbp_unverified": "verifying your profile", "category_seasonal": "the seasonal post"}
    if k in named:
        return named[k]
    if ctx.kind and ctx.kind != "generic":
        return bot.human(k)
    return "your Google profile"


def _deliverable(ctx: bot.Ctx, has_merchant: bool) -> tuple[str, str]:
    if not has_merchant:
        return (ctx.L("Great, let's go. Drafting it now and I'll share the draft right here for a final look. "
                      "Reply CONFIRM once you've seen it and it goes live.",
                      "Badhiya, shuru karte hain. Abhi draft bana rahi hoon aur yahin final look ke liye bhejti hoon. "
                      "Dekh ke CONFIRM reply kariye, phir live kar dungi."), "binary_confirm_cancel")
    return bot.next_step(ctx)


def _customer_reply(ctx: bot.Ctx, msg: str, prior: list[str], done_before: bool) -> Optional[dict]:
    cu = bot.Cust(ctx)
    slots = bot._slots(ctx)
    pick = SLOT_PICK.search(msg or "")
    chosen = None
    if pick and slots:
        if pick.group(1):
            i = int(pick.group(1)) - 1
            chosen = slots[i] if i < len(slots) else None
        else:
            day = pick.group(2)[:3].lower()
            chosen = next((s for s in slots if s.lower().startswith(day)), None)
    if chosen:
        body = (f"Booked ✅ {chosen} at {ctx.name}. Ek din pehle reminder bhej denge. Kuch badle toh yahin bata dijiye."
                if cu.hi else
                f"Booked ✅ {chosen} at {ctx.name}. We'll send a reminder the day before. Reply here if anything changes.")
        return _send(body, "none", "Customer picked a slot; confirming the booking with no further asks.", prior)
    if COMMIT.search(msg or "") or CONFIRM.search(msg or ""):
        if done_before:
            return {"action": "end", "rationale": "Customer already confirmed; nothing more to send."}
        if ctx.kind == "chronic_refill_due":
            body = ("Order confirm ho gaya ✅ Same dose pack kar rahe hain, delivery time ke saath ek message bhejenge."
                    if cu.hi or cu.senior else
                    "Confirmed ✅ We're packing the same-dose refill and will message you the delivery time shortly.")
        elif slots:
            body = (f"Great! {slots[0]} aapke liye hold kar diya ✅ Ek din pehle reminder aayega." if cu.hi else
                    f"Great, we've held {slots[0]} for you ✅ We'll send a reminder the day before.")
        else:
            sp = cu.slot_pref()
            body = (f"Badhiya! Hamari team aapko {sp + ' ' if sp else ''}slots ke saath message karegi ✅" if cu.hi else
                    f"Great! Our team will message you {('with ' + sp + ' ') if sp else ''}slot options shortly ✅")
        return _send(body, "none", "Customer said yes; confirming and closing the ask without further questions.", prior)
    return None


# --------------------------------------------------------------------------- #
# main entry
# --------------------------------------------------------------------------- #

def respond(state: dict, merchant_message: str) -> dict:
    msg = (merchant_message or "").strip()
    turns: list[dict] = state.get("turns") or []
    prior_bot = [t.get("body", "") for t in turns if t.get("from") in ("vera", "bot", "merchant_on_behalf")]
    inbound = [t.get("body", "") for t in turns if t.get("from") not in ("vera", "bot", "merchant_on_behalf")]
    # the current message is normally the last inbound turn; don't count it twice
    earlier_inbound = inbound[:-1] if inbound and _norm(inbound[-1]) == _norm(msg) else inbound
    from_role = state.get("from_role") or "merchant"
    ctx = _ctx(state, msg)
    has_merchant = bool(state.get("merchant"))
    delivered = any("CONFIRM" in b for b in prior_bot)
    closed_loop = any(b.startswith(("Live ✅", "Booked ✅", "Confirmed ✅", "Order confirm", "Great, we've held", "Great! Our team",
                                    "Badhiya! Hamari", "Ho gaya ✅")) or "✅ Scheduled" in b for b in prior_bot)

    # 1. turn cap
    if len(prior_bot) >= MAX_BOT_TURNS:
        return {"action": "end", "rationale": f"{len(prior_bot)} bot turns already; closing instead of over-messaging."}

    # 2. explicit opt-out
    if OPT_OUT.search(msg):
        return {"action": "end", "rationale": "Explicit opt-out; closing immediately and suppressing further sends to this contact."}

    # 3. hostility without an explicit stop
    if HOSTILE.search(msg):
        if any(APOLOGY_MARK in b or "nahi bhejungi" in b for b in prior_bot):
            return {"action": "end", "rationale": "Still hostile after an apology; exiting gracefully."}
        body = ctx.L("Sorry for the bother, I won't message again on this. If you ever want help with your profile, just say 'Hi Vera'. 🙏",
                     "Maaf kijiye, is baare mein dobara message nahi bhejungi (won't message again). Kabhi profile mein madad chahiye ho toh bas 'Hi Vera' likh dijiye. 🙏")
        return _send(body, "none", "Hostile reply: one-line apology with an easy way back, no pitch; will end if it continues.", prior_bot)

    # 4. auto-reply detection (canned text, or the same text repeated)
    canned_len = len(_norm(msg)) >= 25 or len(_norm(msg).split()) >= 5  # "yes"/"confirm" repeats are not canned
    pattern = bool(AUTO_REPLY.search(msg))
    repeat = int(state.get("same_inbound_repeat_count") or 0) if (canned_len or pattern) else 1
    in_conv = sum(1 for b in earlier_inbound if _norm(b) == _norm(msg)) + 1 if (canned_len or pattern) else 1
    count = max(repeat, in_conv)
    looks_auto = pattern or count >= 2
    if looks_auto:
        if count >= 3:
            return {"action": "end", "rationale": f"Same canned reply {count}x: no human on the line. Closing to stop wasting turns."}
        if count == 2:
            return {"action": "wait", "wait_seconds": 86400,
                    "rationale": "Auto-reply again: owner isn't at the phone. Backing off 24h before one retry."}
        if any("auto-reply" in b for b in prior_bot):
            return {"action": "wait", "wait_seconds": 86400, "rationale": "Already flagged the auto-reply once; waiting for the owner."}
        body = ctx.L(f"Looks like an auto-reply 🙂 For whoever reads this at {ctx.name}: one reply of YES from the owner is all I need to go ahead on {_topic(ctx)}.",
                     f"Lagta hai ye auto-reply hai 🙂 {ctx.name} ke owner ke liye: {_topic(ctx)} ke liye bas ek YES reply kaafi hai, baaki main sambhal lungi.")
        return _send(body, "binary_yes_no", "Detected WhatsApp Business auto-reply; one explicit prompt for the owner, then wait/end on repeats.", prior_bot)

    # 5. off-topic ask
    if OFF_TOPIC.search(msg):
        what = OFF_TOPIC.search(msg).group(0)
        what = what.upper() if what.lower() in ("gst", "itr", "tds", "emi", "ca") else what
        body = ctx.L(f"{what} is outside what I can help with, your CA or advisor is the right person for that. "
                     f"Back to {_topic(ctx)}: reply YES and I'll take it from here.",
                     f"{what} mere scope ke bahar hai, iske liye aapke CA/advisor sahi rahenge. "
                     f"Wapas {_topic(ctx)} pe: YES reply kariye, baaki main kar dungi.")
        return _send(body, "binary_yes_no", "Off-topic request politely declined; redirected to the open thread with one CTA.", prior_bot)

    # 7. customer-facing conversations
    if from_role == "customer" or (state.get("customer") and (ctx.t.get("scope") == "customer")):
        out = _customer_reply(ctx, msg, prior_bot, closed_loop)
        if out:
            return out
        if SOFT_NO.search(msg) or THANKS.search(msg):
            return {"action": "end", "rationale": "Customer declined or closed politely; no further messages."}
        body = ("Zaroor. Aapke liye jo time sahi ho bata dijiye, hum usi hisaab se arrange kar denge." if bot.Cust(ctx).hi else
                "Sure, just tell us a time that works and we'll arrange it around you.")
        return _send(body, "open_ended", "Customer replied with something else; keep it easy and let them pick.", prior_bot)

    # 6. busy / later
    if LATER.search(msg) and not CONFIRM.search(msg):
        secs = 86400 if re.search(r"tomorrow|kal|next week", msg, re.I) else 14400
        return {"action": "wait", "wait_seconds": secs, "rationale": "Merchant asked for time; backing off without another nudge."}

    # 9. confirmation after a draft was delivered
    if delivered and (CONFIRM.search(msg) or COMMIT.search(msg)):
        if closed_loop:
            return {"action": "end", "rationale": "Action already confirmed and live; closing the loop."}
        body = ctx.L(f"Live ✅ Done for {ctx.name}. I'll share how it performs (views, calls) in 7 days, nothing else needed from you.",
                     f"Live ✅ {ctx.name} ke liye ho gaya. 7 din mein results (views, calls) share karungi, aapko kuch aur nahi karna.")
        return _send(body, "none", "Merchant confirmed the delivered draft; executing and closing the loop with a results follow-up.", prior_bot)

    # 8. commitment → action mode
    if COMMIT.search(msg) and not SOFT_NO.search(msg) and not NEGATION.search(msg):
        body, cta = _deliverable(ctx, has_merchant)
        return _send(body, cta, "Explicit commitment: switched to action mode and delivered the concrete artifact now, no qualifying questions.", prior_bot)

    # 10. soft no / thanks
    if SOFT_NO.search(msg):
        if any("whenever you want" in b or "jab chahein" in b for b in prior_bot):
            return {"action": "end", "rationale": "Declined twice; exiting."}
        body = ctx.L(f"No problem, I'll leave {_topic(ctx)} here. If you want it later, just reply 'Vera' whenever you want.",
                     f"Koi baat nahi, {_topic(ctx)} yahin chhod deti hoon. Baad mein chahiye ho toh jab chahein 'Vera' likh dijiye.")
        return _send(body, "none", "Soft decline: acknowledge, leave the door open, no further pitch.", prior_bot)
    if THANKS.search(msg):
        return {"action": "end", "rationale": "Merchant closed with thanks; nothing further needed."}

    # 11. question
    if QUESTION.search(msg):
        if PRICE_Q.search(msg):
            amt = ctx.p.get("renewal_amount")
            plan = ctx.p.get("plan") or ctx.sub.get("plan")
            if amt:
                ans = ctx.L(f"The {plan} renewal is ₹{bot.num(amt)}.", f"{plan} renewal ₹{bot.num(amt)} ka hai.")
            elif ctx.top_offer():
                ans = ctx.L(f"Your live offer is '{ctx.top_offer()}', and the draft keeps that price.",
                            f"Aapka live offer '{ctx.top_offer()}' hai, draft mein wahi price rahega.")
            else:
                ans = ctx.L("I'll draft it first, so you see it before anything goes live or costs anything.",
                            "Pehle draft bhejti hoon, kuch bhi live hone ya kharch hone se pehle aap dekh lenge.")
            body = ans + " " + ctx.L("Reply YES to go ahead.", "Aage badhne ke liye YES reply kariye.")
            return _send(body, "binary_yes_no", "Price question answered only with figures from context; single CTA kept.", prior_bot)
        if has_merchant and ctx.kind != "generic":
            draft, cta = bot.next_step(ctx)
            shown = draft.split(". ", 1)[1] if draft.startswith(("Done. ", "Ho gaya. ")) else draft
            body = ctx.L("Here's exactly what it would look like:\n", "Ye dekhiye, aisa dikhega:\n") + shown
            return _send(body, cta, "Merchant asked how/what: answered by showing the actual draft (show, don't qualify).", prior_bot)
        body = ctx.L(f"Good question. I don't have that in your account data, so I won't guess. I'll check and come back. Meanwhile, reply YES if you'd like me to go ahead on {_topic(ctx)}.",
                     f"Achha sawaal. Ye aapke account data mein nahi hai, toh main guess nahi karungi, check karke bataungi. Tab tak {_topic(ctx)} pe aage badhna ho toh YES bhejiye.")
        return _send(body, "binary_yes_no", "Question not answerable from context: honest 'will check', no fabrication.", prior_bot)

    # 12. anything else: treat as information and move to the concrete step
    if ctx.kind == "curious_ask_due" and has_merchant and len(msg) > 2:
        service = re.sub(r"\b(mostly|mainly|zyada|sabse zyada|i think|probably)\b", "", msg, flags=re.I).strip(" .!,")[:60] or msg[:60]
        post, price_note = bot.service_post(ctx, service)
        body = ctx.L(f"Got it: {service}. Google post draft:\n{post}\n{price_note}Reply CONFIRM to publish, or send edits.",
                     f"Samajh gayi: {service}. Google post draft:\n{post}\n{price_note}Publish ke liye CONFIRM bhejiye, ya edits bata dijiye.")
        return _send(body, "binary_confirm_cancel", "Merchant answered the curious-ask; turned the answer straight into a drafted post.", prior_bot)
    if has_merchant:
        body, cta = bot.next_step(ctx)
        lead = ctx.L("Noted, thanks. ", "Noted, shukriya. ")
        shown = body.split(". ", 1)[1] if body.startswith(("Done. ", "Ho gaya. ")) else body
        return _send(lead + shown, cta,
                     "Neutral/informational reply: acknowledged and moved to the concrete next step.", prior_bot)
    body = ctx.L("Noted, thanks. Reply YES and I'll draft the next step for you to review.",
                 "Noted, shukriya. YES bhejiye, main next step draft karke review ke liye bhejti hoon.")
    return _send(body, "binary_yes_no", "Neutral reply with no context loaded; one low-friction next step.", prior_bot)
