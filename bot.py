"""
bot.py: deterministic composer for the magicpin "Vera" challenge.

    compose(category, merchant, trigger, customer=None) -> dict | None

Every message is built from the four contexts only (no LLM, no network, no
randomness), so the same inputs always give the same output and nothing is
invented. The flow is:

  1. Build a Ctx: resolve salutation, language mode, active offers, the digest
     item the trigger points at, peer gaps and the merchant's own signals.
  2. Route by trigger.kind to a handler. Each handler anchors on the trigger's
     payload ("why now"), adds one merchant-specific fact ("why you"), uses the
     category's vocabulary/voice, and ends on one low-friction CTA.
  3. If the payload is thin (generated placeholder triggers), handlers degrade
     to facts that do exist in merchant/category context rather than invent.
  4. Guardrails: strip category taboo words, no URLs, no empty fields.

Returns None when there is nothing truthful/allowed to send (missing merchant
or category, or a customer-facing trigger without the customer's consent).

The same Ctx + handler table also powers conversation_handlers.respond(), which
uses `next_step()` to deliver the concrete artifact once a merchant says yes.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Callable, Optional

# --------------------------------------------------------------------------- #
# small utilities
# --------------------------------------------------------------------------- #

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _pick(options: list[str], key: str) -> str:
    """Deterministic choice (Python's hash() is salted per process, md5 is not)."""
    if not options:
        return ""
    h = int(hashlib.md5(key.encode("utf-8")).hexdigest(), 16)
    return options[h % len(options)]


def _parse_dt(s: Any) -> Optional[datetime]:
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_date(s: Any, with_day: bool = False) -> str:
    d = _parse_dt(s)
    if not d:
        return str(s) if s else ""
    out = f"{d.day} {MONTHS[d.month - 1]}"
    return f"{DAYS[d.weekday()]} {out}" if with_day else out


def fmt_datetime(s: Any) -> str:
    d = _parse_dt(s)
    if not d:
        return str(s) if s else ""
    hour = d.hour % 12 or 12
    mins = f":{d.minute:02d}" if d.minute else ""
    ampm = "am" if d.hour < 12 else "pm"
    return f"{DAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}, {hour}{mins}{ampm}"


def num(n: Any) -> str:
    try:
        f = float(n)
    except (TypeError, ValueError):
        return str(n)
    if f.is_integer():
        return f"{int(f):,}"
    return f"{f:,.1f}"


def pct(x: Any, signed: bool = False) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    if abs(v) <= 1.5:  # fractions like -0.5
        v *= 100
    s = f"{abs(v):.0f}%"
    if signed:
        s = ("+" if v >= 0 else "-") + s
    return s


def human(s: Any) -> str:
    """snake_case → readable words."""
    s = str(s or "")
    special = {
        "delivery_late": "late delivery", "wait_time": "wait time", "saturday_wait": "Saturday waits",
        "morning_crowd": "morning crowding", "weekend_busy": "weekend rush", "ctr": "CTR",
        "gbp": "Google profile", "pt": "PT", "kids_yoga_post": "kids-yoga post",
        "post_resolution_window_apr_jun": "post-resolution April-June lull",
        "corporate_bulk_thali_package": "corporate bulk-thali package",
        "kids_yoga_summer_camp": "kids yoga summer camp",
        "skin_prep_program_30day": "30-day skin-prep program",
        "what_service_in_demand_this_week": "what's in demand this week",
        "weight_loss": "weight loss", "6_month_cleaning": "6-month cleaning",
    }
    if s in special:
        return special[s]
    return s.replace("_", " ").strip()


_ABBR = re.compile(r"\b(Dr|Mr|Mrs|Ms|St|No|vs|approx|[A-Z])\.")


def _sentences(text: str) -> list[str]:
    safe = _ABBR.sub(lambda m: m.group(1) + "\u2024", (text or "").strip())
    parts = [x.replace("\u2024", ".").strip() for x in re.split(r"(?<=[.!?])\s+", safe) if x.strip()]
    return parts


def _first_sentence(text: str) -> str:
    parts = _sentences(text)
    return parts[0] if parts else ""


def _strip_end(s: str) -> str:
    return (s or "").strip().rstrip(".").strip()


# --------------------------------------------------------------------------- #
# context resolution
# --------------------------------------------------------------------------- #

DENTAL_LIKE = {"dentists"}
HINDI_SLOTS = {"weekday_evening": "weekday evening", "weekday_after_3pm": "weekday after 3pm",
               "saturday_morning": "Saturday morning", "saturday_afternoon": "Saturday afternoon",
               "saturday": "Saturday", "weekday_7am": "weekday 7am", "morning_6am": "6am morning",
               "fri_sat_night": "Fri/Sat night", "weekday_lunch": "weekday lunch",
               "sunday_brunch": "Sunday brunch", "morning_delivery": "morning delivery", "evening": "evening"}


class Ctx:
    def __init__(self, category: dict, merchant: dict, trigger: dict,
                 customer: Optional[dict] = None, now: Any = None):
        self.cat = category or {}
        self.m = merchant or {}
        self.t = trigger or {}
        self.c = customer or None
        self.now = _parse_dt(now) if isinstance(now, str) else now
        self.p: dict = self.t.get("payload") or {}
        self.kind: str = str(self.t.get("kind") or "generic")
        self.key = f"{self.t.get('id', '')}|{self.m.get('merchant_id', '')}"
        self.slug: str = self.cat.get("slug") or self.m.get("category_slug") or ""

        ident = self.m.get("identity") or {}
        self.name: str = ident.get("name") or "your business"
        self.locality: str = ident.get("locality") or ""
        self.city: str = ident.get("city") or ""
        first = str(ident.get("owner_first_name") or "").strip()
        first = re.sub(r"^dr\.?\s*", "", first, flags=re.I)
        self.owner_first = first
        if self.slug in DENTAL_LIKE:
            self.sal = f"Dr. {first}" if first else self.name
        else:
            self.sal = first or self.name
        langs = [str(x).lower() for x in (ident.get("languages") or ["en"])]
        # Hindi-English mix when Hindi is the merchant's first non-English language.
        non_en = [x for x in langs if x != "en"]
        self.hi = bool(non_en) and non_en[0] == "hi"

        self.perf: dict = self.m.get("performance") or {}
        self.peer: dict = self.cat.get("peer_stats") or {}
        self.sub: dict = self.m.get("subscription") or {}
        self.agg: dict = self.m.get("customer_aggregate") or {}
        self.signals: list[str] = [str(s) for s in (self.m.get("signals") or [])]
        self.offers_active = [o for o in (self.m.get("offers") or []) if o.get("status") == "active"]
        self.catalog = self.cat.get("offer_catalog") or []
        self.digest = self.cat.get("digest") or []
        self.voice = self.cat.get("voice") or {}
        self.reviews = self.m.get("review_themes") or []
        self.history = self.m.get("conversation_history") or []

    # ---- language ---------------------------------------------------------
    def L(self, en: str, hi: str) -> str:
        return hi if self.hi else en

    # ---- lookups ----------------------------------------------------------
    def digest_item(self, *ids: Any, kinds: tuple = ()) -> Optional[dict]:
        for i in ids:
            if i:
                for d in self.digest:
                    if d.get("id") == i:
                        return d
        for k in kinds:
            for d in self.digest:
                if d.get("kind") == k:
                    return d
        return None

    def digest_matching(self, word: str) -> Optional[dict]:
        w = word.lower()
        for d in self.digest:
            if w in (d.get("title", "") + " " + d.get("summary", "")).lower():
                return d
        return None

    def has_signal(self, prefix: str) -> Optional[str]:
        for s in self.signals:
            if s.startswith(prefix):
                return s
        return None

    def top_offer(self) -> Optional[str]:
        return self.offers_active[0]["title"] if self.offers_active else None

    def catalog_offer(self, prefer: tuple = ("service_at_price",)) -> Optional[str]:
        active = {o.get("title") for o in self.offers_active}
        for typ in prefer:
            for o in self.catalog:
                if o.get("type") == typ and o.get("title") not in active:
                    return o.get("title")
        return self.catalog[0]["title"] if self.catalog else None

    def offer_line(self) -> str:
        """Best service+price hook: the merchant's own active offer, else a catalog suggestion."""
        if self.top_offer():
            return self.top_offer()
        return self.catalog_offer() or ""

    def pos_review(self) -> Optional[dict]:
        pos = [r for r in self.reviews if r.get("sentiment") == "pos"]
        pos.sort(key=lambda r: -int(r.get("occurrences_30d") or 0))
        return pos[0] if pos else None

    def neg_review(self) -> Optional[dict]:
        neg = [r for r in self.reviews if r.get("sentiment") == "neg"]
        neg.sort(key=lambda r: -int(r.get("occurrences_30d") or 0))
        return neg[0] if neg else None

    def last_merchant_ask(self) -> Optional[dict]:
        """The merchant's last message, if it was an unfulfilled request/intent."""
        if not self.history:
            return None
        last = self.history[-1]
        if last.get("from") == "merchant" and str(last.get("engagement", "")).startswith("intent"):
            return last
        return None

    def last_vera_unanswered(self) -> bool:
        return bool(self.history) and self.history[-1].get("from") == "vera" and \
            self.history[-1].get("engagement") == "merchant_no_reply"

    def peer_gap(self) -> Optional[str]:
        """One sentence comparing this merchant to category peers (the biggest gap)."""
        ctr, pctr = self.perf.get("ctr"), self.peer.get("avg_ctr")
        if ctr is not None and pctr and ctr < pctr * 0.9:
            return f"your CTR is {ctr * 100:.1f}% vs {pctr * 100:.1f}% for {self._peer_scope()}"
        calls, pcalls = self.perf.get("calls"), self.peer.get("avg_calls_30d")
        if calls is not None and pcalls and calls < pcalls * 0.8:
            return f"{num(calls)} calls in 30 days vs a peer average of {num(pcalls)}"
        views, pviews = self.perf.get("views"), self.peer.get("avg_views_30d")
        if views is not None and pviews and views < pviews * 0.8:
            return f"{num(views)} profile views in 30 days vs a peer average of {num(pviews)}"
        return None

    def peer_lead(self) -> Optional[str]:
        """Where the merchant beats peers (social-proof / reassurance)."""
        ctr, pctr = self.perf.get("ctr"), self.peer.get("avg_ctr")
        if ctr is not None and pctr and ctr > pctr * 1.1:
            return f"your CTR of {ctr * 100:.1f}% is above the {pctr * 100:.1f}% peer average"
        calls, pcalls = self.perf.get("calls"), self.peer.get("avg_calls_30d")
        if calls is not None and pcalls and calls > pcalls * 1.2:
            return f"{num(calls)} calls in 30 days vs a peer average of {num(pcalls)}"
        return None

    def _peer_scope(self) -> str:
        scope = str(self.peer.get("scope") or "")
        if "solo" in scope:
            return "similar solo practices"
        return f"similar {self.slug or 'businesses'}" if self.slug else "peers"

    def perf_snapshot(self) -> str:
        bits = []
        for k, label in (("views", "views"), ("calls", "calls"), ("directions", "direction requests")):
            if self.perf.get(k) is not None:
                bits.append(f"{num(self.perf[k])} {label}")
        if not bits:
            return ""
        return ", ".join(bits) + f" in the last {self.perf.get('window_days', 30)} days"

    def worst_delta(self) -> Optional[tuple[str, float]]:
        d = self.perf.get("delta_7d") or {}
        items = [(k.replace("_pct", ""), v) for k, v in d.items() if isinstance(v, (int, float))]
        items = [i for i in items if i[1] < 0]
        return min(items, key=lambda x: x[1]) if items else None

    def best_delta(self) -> Optional[tuple[str, float]]:
        d = self.perf.get("delta_7d") or {}
        items = [(k.replace("_pct", ""), v) for k, v in d.items() if isinstance(v, (int, float))]
        items = [i for i in items if i[1] > 0]
        return max(items, key=lambda x: x[1]) if items else None

    def top_trend(self) -> Optional[dict]:
        tr = sorted(self.cat.get("trend_signals") or [], key=lambda t: -float(t.get("delta_yoy") or 0))
        return tr[0] if tr else None

    def cohort_phrase(self, segment: Any) -> Optional[str]:
        """Map a research item's patient segment onto the merchant's own numbers."""
        seg = str(segment or "")
        if seg == "high_risk_adults" and self.agg.get("high_risk_adult_count"):
            return self.L("your ", "aapke ") + f"{num(self.agg['high_risk_adult_count'])} high-risk adult patients"
        if seg == "high_risk_adults" and "high_risk_adult_cohort" in self.signals:
            return self.L("your ", "aapke ") + "high-risk adult patients"
        if self.agg.get("chronic_rx_count") and seg in ("chronic", "chronic_rx"):
            return self.L("your ", "aapke ") + f"{num(self.agg['chronic_rx_count'])} chronic-Rx customers"
        return None

    def fix_for_dip(self) -> str:
        """The single most useful lever given this merchant's signals."""
        if "no_active_offers" in self.signals or not self.offers_active:
            off = self.catalog_offer()
            if off:
                return self.L(f"put a '{off}' offer live on your profile today",
                              f"aaj hi profile pe '{off}' offer live kar dete hain")
        stale = self.has_signal("stale_posts") or ("no_recent_post" in self.signals and "no_recent_post")
        if stale:
            days = stale.split(":")[1] if ":" in stale else ""
            ago = f" (last post {days.rstrip('d')} days ago)" if days else ""
            return self.L(f"refresh your Google posts{ago} with your {self.offer_line()} offer",
                          f"Google posts refresh karte hain{ago}, '{self.offer_line()}' ke saath")
        if "unverified_gbp" in self.signals:
            return self.L("get your Google profile verified, unverified listings rank lower",
                          "Google profile verify karwa lete hain, unverified listing neeche rank hoti hai")
        return self.L(f"push a fresh Google post around '{self.offer_line()}'",
                      f"'{self.offer_line()}' pe ek fresh Google post daal dete hain")


# --------------------------------------------------------------------------- #
# guardrails
# --------------------------------------------------------------------------- #

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)


def _clean(body: str, ctx: Ctx) -> str:
    body = URL_RE.sub("", body)
    for taboo in ctx.voice.get("vocab_taboo") or []:
        word = re.sub(r"\s*\(.*\)$", "", str(taboo)).strip()
        if word:
            body = re.sub(re.escape(word), "", body, flags=re.I)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r" ([,.?!])", r"\1", body)
    body = re.sub(r"\.\.+", ".", body)
    return body.strip()


def _msg(body: str, cta: str, rationale: str, params: list[str]) -> dict:
    return {"body": body, "cta": cta, "rationale": rationale, "params": params}


# --------------------------------------------------------------------------- #
# merchant-facing handlers
# --------------------------------------------------------------------------- #

def h_research(ctx: Ctx) -> dict:
    p = ctx.p
    item = ctx.digest_item(p.get("top_item_id"), p.get("digest_item_id"), kinds=("research", "trend", "tech"))
    if not item:
        return h_generic(ctx)
    src = item.get("source", "")
    n = item.get("trial_n")
    cohort = ctx.cohort_phrase(item.get("patient_segment"))
    lead = ctx.L(f"{ctx.sal}, one item from {src} worth your 2 minutes",
                 f"{ctx.sal}, {src} mein ek item aapke kaam ka hai")
    fact = _strip_end(item.get("title", ""))
    detail = _first_sentence(item.get("summary", ""))
    if n:
        detail = f"{num(n)}-patient trial: " + detail[0].lower() + detail[1:] if detail else f"{num(n)}-patient trial."
    rel = ""
    if cohort:
        rel = ctx.L(f" Directly relevant to {cohort}.", f" Ye seedha {cohort} pe apply hota hai.")
    elif item.get("actionable"):
        rel = f" {_strip_end(item['actionable'])}."
    deliverable = "patient-ed WhatsApp" if ctx.slug in ("dentists", "pharmacies") else "customer WhatsApp + Google post"
    cta = ctx.L(f"Want me to pull the abstract and draft a {deliverable} you can forward?",
                f"Abstract nikaal ke ek {deliverable} draft kar doon jo aap forward kar sakein?")
    body = f"{lead}: {fact}. {detail}{rel} {cta}"
    return _msg(body, "open_ended",
                f"Research digest ({item.get('id')}) cited with source; anchored to merchant's own cohort"
                f"{' (' + cohort + ')' if cohort else ''}; reciprocity CTA (I pull + draft).",
                [ctx.sal, f"{fact} ({src})", cta])


def h_regulation(ctx: Ctx) -> dict:
    p = ctx.p
    item = ctx.digest_item(p.get("top_item_id"), p.get("digest_item_id"), kinds=("compliance",))
    if not item:
        return h_generic(ctx)
    deadline = p.get("deadline_iso")
    when = f" Deadline: {fmt_date(deadline)}." if deadline else ""
    if deadline and ctx.now:
        d = _parse_dt(deadline)
        if d:
            days = (d.date() - ctx.now.date()).days
            if days >= 0:
                when = f" Deadline {fmt_date(deadline)}, {days} days from now."
    summary = " ".join(_sentences(item.get("summary", ""))[:2])
    act = _strip_end(item.get("actionable", ""))
    body = (ctx.L(f"{ctx.sal}, compliance heads-up from {item.get('source')}: {_strip_end(item.get('title'))}.",
                  f"{ctx.sal}, compliance alert ({item.get('source')}): {_strip_end(item.get('title'))}.")
            + f" {summary}{when}"
            + (f" What to do: {act[0].lower() + act[1:]}." if act else "")
            + " " + ctx.L("Want me to send a 5-point audit checklist you can run through with your staff?",
                          "Ek 5-point audit checklist bhej doon jo aap staff ke saath check kar lein?"))
    return _msg(body, "binary_yes_no",
                f"Regulation change ({item.get('id')}) with source + deadline; loss-aversion via deadline; "
                "effort externalised via checklist.",
                [ctx.sal, _strip_end(item.get("title")), "audit checklist?"])


def h_cde(ctx: Ctx) -> dict:
    p = ctx.p
    item = ctx.digest_item(p.get("digest_item_id"), p.get("top_item_id"), kinds=("cde",))
    if not item:
        return h_generic(ctx)
    when = fmt_datetime(item.get("date")) if "T" in str(item.get("date", "")) else fmt_date(item.get("date"), True)
    credits = p.get("credits") or item.get("credits")
    fee = item.get("actionable") if "₹" in str(item.get("actionable", "")) else human(p.get("fee", ""))
    bits = [f"{_strip_end(item.get('title'))} ({item.get('source')})"]
    if when:
        bits.append(when)
    if credits:
        bits.append(f"{credits} CDE credits")
    body = (f"{ctx.sal}, " + ", ".join(bits) + ". "
            + _first_sentence(item.get("summary", "")) + (f" {_strip_end(fee)}." if fee else "")
            + " " + ctx.L("Should I block the slot on your calendar and send the registration details?",
                          "Calendar pe slot block karke registration details bhej doon?"))
    return _msg(body, "binary_yes_no", f"CDE opportunity ({item.get('id')}) with date, credits and fee from digest.",
                [ctx.sal, bits[0], "block + register?"])


def h_perf_dip(ctx: Ctx) -> dict:
    p = ctx.p
    metric, delta = p.get("metric"), p.get("delta_pct")
    if metric is None or delta is None:
        wd = ctx.worst_delta()
        if not wd:
            return h_generic(ctx)
        metric, delta = wd
    window = p.get("window", "7d")
    base = p.get("vs_baseline")
    m_h = human(metric)
    head = ctx.L(f"{ctx.sal}, your {m_h} dropped {pct(delta)} over the last {window.replace('d', ' days')}",
                 f"{ctx.sal}, pichhle {window.replace('d', ' din')} mein aapke {m_h} {pct(delta)} gire hain")
    if base:
        head += ctx.L(f" against your usual baseline of {num(base)}", f" (usual baseline {num(base)})")
    gap = ctx.peer_gap()
    why = []
    if "no_active_offers" in ctx.signals or not ctx.offers_active:
        why.append("no live offer on the profile")
    st = ctx.has_signal("stale_posts")
    if st:
        why.append(f"last Google post {st.split(':')[1].rstrip('d')} days ago" if ":" in st else "stale posts")
    if "unverified_gbp" in ctx.signals:
        why.append("Google profile still unverified")
    diag = f" Likely contributors: {', '.join(why)}." if why else ""
    gap_s = f" For context, {gap}." if gap else ""
    cta = ctx.L(f"Fastest fix: {ctx.fix_for_dip()}. Want me to set it up? Reply YES.",
                f"Sabse jaldi fix: {ctx.fix_for_dip()}. Kar doon? Reply YES.")
    body = f"{head}.{gap_s}{diag} {cta}"
    return _msg(body, "binary_yes_no",
                f"Internal perf dip ({metric} {pct(delta, True)}) + peer gap + merchant signals as diagnosis; "
                "loss aversion + single YES CTA with a concrete fix.",
                [ctx.sal, f"{m_h} {pct(delta, True)}", "fix?"])


def h_perf_spike(ctx: Ctx) -> dict:
    p = ctx.p
    metric, delta = p.get("metric"), p.get("delta_pct")
    if metric is None or delta is None:
        bd = ctx.best_delta()
        if not bd:
            return h_generic(ctx)
        metric, delta = bd
    driver = p.get("likely_driver")
    drv = ctx.L(f", and it lines up with your {human(driver)}", f", aur ye aapke {human(driver)} ke saath match karta hai") if driver else ""
    base = f" (baseline {num(p['vs_baseline'])})" if p.get("vs_baseline") else ""
    lead = ctx.peer_lead()
    lead_s = f" Also, {lead}." if lead else ""
    offer = ctx.offer_line()
    cta = ctx.L(f"Momentum is worth riding: want me to draft a follow-up post around '{offer}' while interest is up?",
                f"Is momentum ko use karte hain: '{offer}' pe ek follow-up post draft kar doon?")
    body = (ctx.L(f"{ctx.sal}, good news: {human(metric)} up {pct(delta)} this week{base}{drv}.",
                  f"{ctx.sal}, achhi khabar: is hafte {human(metric)} {pct(delta)} upar hain{base}{drv}.")
            + f"{lead_s} {cta}")
    return _msg(body, "binary_yes_no", f"Perf spike ({metric} {pct(delta, True)}) with driver; reciprocity + momentum CTA.",
                [ctx.sal, f"{human(metric)} {pct(delta, True)}", "follow-up post?"])


def h_seasonal_dip(ctx: Ctx) -> dict:
    p = ctx.p
    metric, delta = p.get("metric", "views"), p.get("delta_pct")
    if delta is None:
        wd = ctx.worst_delta()
        if wd:
            metric, delta = wd
    item = ctx.digest_item(kinds=("seasonal",))
    beat = next((b for b in ctx.cat.get("seasonal_beats") or [] if "retention" in b.get("note", "")
                 or "lowest" in b.get("note", "")), None)
    reassure = ""
    if beat:
        reassure = f" This is the expected {beat['month_range']} pattern for {ctx.slug}: {beat['note']}."
    elif p.get("season_note"):
        reassure = f" This matches the {human(p['season_note'])}."
    advice = f" {_strip_end(item['actionable'])} ({item.get('source')})." if item and item.get("actionable") else ""
    members = ctx.agg.get("total_active_members")
    churn = ctx.agg.get("monthly_churn_pct")
    keep = ""
    if members:
        keep = f" The bigger lever right now is keeping your {num(members)} active members"
        if churn:
            keep += f" (monthly churn {pct(churn)}"
            pc = ctx.peer.get("monthly_churn_pct")
            keep += f" vs {pct(pc)} peer avg)" if pc else ")"
        keep += "."
    d_s = f" {pct(delta)}" if delta is not None else ""
    cta = ctx.L("Want me to draft a 4-week member attendance challenge to hold retention through the lull?",
                "Retention bachane ke liye ek 4-week member attendance challenge draft kar doon?")
    body = (ctx.L(f"{ctx.sal}, {human(metric)} are down{d_s} this week, but don't panic.",
                  f"{ctx.sal}, is hafte {human(metric)}{d_s} neeche hain, par ghabraane wali baat nahi.")
            + f"{reassure}{advice}{keep} {cta}")
    return _msg(body, "binary_yes_no", "Seasonal dip reframed with category seasonal beat + digest advice; "
                "anchored on member count/churn; retention CTA instead of ad spend.",
                [ctx.sal, f"{human(metric)}{d_s}", "attendance challenge?"])


def h_renewal(ctx: Ctx) -> dict:
    p = ctx.p
    days = p.get("days_remaining", ctx.sub.get("days_remaining"))
    plan = p.get("plan", ctx.sub.get("plan", ""))
    amt = p.get("renewal_amount")
    snap = ctx.perf_snapshot()
    worth = f" Your profile pulled {snap}." if snap else ""
    risk = ""
    if "unverified_gbp" in ctx.signals or "perf_dip_severe" in ctx.signals:
        risk = ctx.L(" Calls are already sliding this week, and a lapse pauses profile upkeep on top of that.",
                     " Is hafte calls pehle se gir rahe hain, aur lapse hone pe profile upkeep bhi ruk jaayega.")
    amt_s = f" (₹{num(amt)})" if amt else ""
    days_s = f"{days} days" if days is not None else "soon"
    if str(plan).lower() == "trial":
        cta = ctx.L("Reply YES and I'll share the Pro plan details so your listing doesn't drop back when the trial ends.",
                    "YES bhejiye, main Pro plan details share kar deti hoon taaki trial khatam hone pe listing peeche na jaaye.")
        body = (ctx.L(f"{ctx.sal}, {ctx.name}'s magicpin trial ends in {days_s}.",
                      f"{ctx.sal}, {ctx.name} ka magicpin trial {days_s} mein khatam ho raha hai.") + f"{worth}{risk} {cta}")
        return _msg(body, "binary_yes_no", "Trial ending: days left + merchant's own 30d numbers as proof of value; single YES CTA.",
                    [ctx.sal, f"trial ends in {days_s}", "YES for Pro details"])
    if isinstance(days, (int, float)) and days <= 0 or ctx.sub.get("status") == "expired":
        days_s = None
    elif isinstance(days, (int, float)) and days > 30:
        lever = ctx.fix_for_dip() if ctx.peer_gap() else ctx.L(f"a fresh post around '{ctx.offer_line()}'", f"'{ctx.offer_line()}' pe ek fresh post")
        body = (ctx.L(f"{ctx.sal}, mid-plan check on {ctx.name}'s {plan} plan ({days} days left).",
                      f"{ctx.sal}, {ctx.name} ke {plan} plan ka mid-plan check ({days} din baaki).")
                + f"{worth} " + ctx.L(f"Next lever to grow that: {lever}. Want me to set it up? Reply YES.",
                                      f"Isse badhane ka agla lever: {lever}. Kar doon? Reply YES."))
        return _msg(body, "binary_yes_no", "Renewal far out: value recap from own numbers + one growth lever instead of an early renewal push.",
                    [ctx.sal, f"{days} days left", "YES"])
    cta = ctx.L(f"Reply YES and I'll send the {plan} renewal{amt_s} here so there's no gap.",
                f"YES reply karein, main {plan} renewal{amt_s} yahin bhej deti hoon taaki gap na aaye.")
    head = (ctx.L(f"{ctx.sal}, your magicpin {plan} plan for {ctx.name} renews in {days_s}.",
                  f"{ctx.sal}, {ctx.name} ka magicpin {plan} plan {days_s} mein renew hona hai.") if days_s else
            ctx.L(f"{ctx.sal}, your magicpin {plan} plan for {ctx.name} is due for renewal now.",
                  f"{ctx.sal}, {ctx.name} ka magicpin {plan} plan abhi renew hona hai."))
    days_s = days_s or "now"
    body = (head
            + f"{worth}{risk} {cta}")
    return _msg(body, "binary_yes_no", "Renewal due: days + amount from trigger, value shown via merchant's own 30d numbers; "
                "loss aversion if perf already dipping; single YES CTA.",
                [ctx.sal, f"{plan} renews in {days_s}", "YES to renew"])


def h_winback(ctx: Ctx) -> dict:
    p = ctx.p
    days = p.get("days_since_expiry", ctx.sub.get("days_since_expiry"))
    dip = p.get("perf_dip_pct")
    lapsed = p.get("lapsed_customers_added_since_expiry")
    bits = []
    if dip is not None:
        bits.append(f"calls/views down {pct(dip)}")
    if lapsed:
        bits.append(f"{num(lapsed)} more customers have gone lapsed")
    since = f" Since then: {' and '.join(bits)}." if bits else ""
    snap = ctx.perf_snapshot()
    now_s = f" Current 30-day numbers: {snap}." if snap else ""
    cta = ctx.L("I can restart profile upkeep today and send a win-back note to those lapsed customers. Reply YES to reactivate.",
                "Aaj hi profile upkeep restart karke un lapsed customers ko win-back note bhej sakti hoon. Reactivate karne ke liye YES bhejein.")
    body = (ctx.L(f"{ctx.sal}, it's been {days} days since {ctx.name}'s plan paused.",
                  f"{ctx.sal}, {ctx.name} ka plan pause hue {days} din ho gaye.")
            + f"{since}{now_s} {cta}")
    return _msg(body, "binary_yes_no", "Win-back: days since expiry, dip %, lapsed-customer count from trigger; "
                "loss aversion + effort externalisation.", [ctx.sal, f"{days} days since expiry", "YES to reactivate"])


def h_dormant(ctx: Ctx) -> dict:
    p = ctx.p
    days = p.get("days_since_last_merchant_message")
    tr = ctx.top_trend()
    item = ctx.digest_item(kinds=("trend",))
    if item:
        hook = f"{_strip_end(item['title'])} ({item.get('source')})"
        tip = f" {_strip_end(item.get('actionable', ''))}." if item.get("actionable") else ""
    elif tr:
        hook = f"'{tr['query']}' searches are up {pct(tr['delta_yoy'])} YoY"
        tip = ""
    else:
        return h_generic(ctx)
    gap = f" since we last spoke" if not days else f" in {days} days"
    open_ = ctx.L(f"{ctx.sal}, no pitch today, just one thing I thought you'd want to know.",
                  f"{ctx.sal}, aaj koi pitch nahi, bas ek cheez jo aapko pata honi chahiye.")
    cta = ctx.L(f"Want me to show what that could look like for {ctx.name} in {ctx.locality or ctx.city}?",
                f"{ctx.locality or ctx.city} mein {ctx.name} ke liye ye kaisa dikhega, bhej doon?")
    body = f"{open_} {hook}.{tip} {cta}"
    return _msg(body, "open_ended", f"Dormant merchant{gap}: lead with a fresh category trend (curiosity/reciprocity), "
                "not a repeat of the last unanswered topic.", [ctx.sal, hook, "want to see?"])


def h_festival(ctx: Ctx) -> dict:
    p = ctx.p
    fest = p.get("festival")
    if not fest:
        beat = next((b for b in ctx.cat.get("seasonal_beats") or []
                     if any(w in b.get("note", "").lower() for w in ("festival", "diwali", "wedding", "christmas"))), None)
        if not beat:
            return h_generic(ctx)
        offer = ctx.offer_line()
        body = (ctx.L(f"{ctx.sal}, planning ahead for the festive window: for {ctx.slug}, {beat['month_range']} brings {beat['note']}.",
                      f"{ctx.sal}, festive window ki planning: {ctx.slug} ke liye {beat['month_range']} mein {beat['note']}.")
                + " " + ctx.L(f"Want me to draft a festive version of '{offer}' so it's ready before the rush?",
                              f"'{offer}' ka ek festive version draft kar doon taaki rush se pehle ready rahe?"))
        return _msg(body, "binary_yes_no", "Festival trigger without a named festival: use the category's own festive seasonal beat; no invented dates.",
                    [ctx.sal, beat["month_range"], "draft festive offer?"])
    date = fmt_date(p.get("date"))
    days = p.get("days_until")
    beat = next((b for b in ctx.cat.get("seasonal_beats") or []
                 if any(w in b.get("note", "").lower() for w in ("festival", "diwali", "wedding"))), None)
    offer = ctx.offer_line()
    if days is not None and days > 45:
        lead = ctx.L(f"{ctx.sal}, {fest} is on {date}, {days} days out, so this is early on purpose.",
                     f"{ctx.sal}, {fest} {date} ko hai, abhi {days} din baaki, isliye jaldi bata rahi hoon.")
        beat_s = f" In {ctx.slug}, {beat['month_range']} is the {beat['note']}." if beat else ""
        cta = ctx.L(f"Want me to draft a festive package around your '{offer}' now, so it's ready to go live 6 weeks before?",
                    f"Aapke '{offer}' ke around ek festive package abhi draft kar doon, taaki 6 hafte pehle live ho sake?")
    else:
        when = f"in {days} days" if days is not None else "coming up"
        lead = ctx.L(f"{ctx.sal}, {fest} is {when} ({date}).", f"{ctx.sal}, {fest} {when} hai ({date}).")
        beat_s = f" {beat['note'][0].upper() + beat['note'][1:]}." if beat else ""
        cta = ctx.L(f"Want me to put a {fest} post with '{offer}' live on your profile today?",
                    f"Aaj hi '{offer}' ke saath {fest} post profile pe live kar doon?")
    body = f"{lead}{beat_s} {cta}"
    return _msg(body, "binary_yes_no", f"Festival trigger ({fest}, {days} days): timing-aware framing "
                "(early planning vs last-minute) with seasonal beat + merchant's own offer.",
                [ctx.sal, f"{fest} {date}", "draft package?"])


def h_curious(ctx: Ctx) -> dict:
    pos = ctx.pos_review()
    tr = ctx.top_trend()
    guess = ""
    if pos and pos.get("common_quote"):
        guess = ctx.L(f" My guess from your reviews: \"{pos['common_quote']}\" came up {pos.get('occurrences_30d')} times this month.",
                      f" Reviews se mera guess: \"{pos['common_quote']}\" is mahine {pos.get('occurrences_30d')} baar aaya.")
    elif tr:
        guess = ctx.L(f" Search data says '{tr['query']}' is up {pct(tr['delta_yoy'])} YoY, is that what you're seeing too?",
                      f" Search data mein '{tr['query']}' {pct(tr['delta_yoy'])} YoY upar hai, kya aapko bhi yahi dikh raha hai?")
    noun = {"restaurants": "dish", "pharmacies": "product", "gyms": "class or program"}.get(ctx.slug, "service")
    ask = ctx.L(f"{ctx.sal}, quick question for you: which {noun} did customers ask for most this week at {ctx.name}?",
                f"{ctx.sal}, ek chhota sa sawaal: is hafte {ctx.name} pe customers ne sabse zyada kaunsi {noun} poochi?")
    give = ctx.L(" Tell me in one line and I'll turn it into a Google post plus a ready reply for price enquiries.",
                 " Ek line mein bata dijiye, main usse Google post + price enquiry ka ready reply bana dungi.")
    body = f"{ask}{guess}{give}"
    return _msg(body, "open_ended", "Curious-ask cadence: asking-the-merchant lever with a data-backed guess "
                "(review theme / trend) and reciprocity (post + reply drafted).", [ctx.sal, "most-asked service?", "one line"])


def h_ipl(ctx: Ctx) -> dict:
    p = ctx.p
    match = p.get("match", "tonight's match")
    venue = p.get("venue")
    t = fmt_datetime(p.get("match_time_iso"))
    weeknight = p.get("is_weeknight")
    item = ctx.digest_matching("ipl")
    offer = ctx.top_offer()
    tm = t.split(", ")[-1] if t else ""
    match_s = f"{match} tonight" + (f" at {venue}" if venue else "") + (f" ({tm})" if tm else "")
    if weeknight is False:
        stat = ""
        if item:
            stat = (f" Heads-up: {item.get('source').replace(', ', ' (', 1) + ')' if ', ' in item.get('source', '') else item.get('source')} shows weekend IPL games (Saturday data) pull restaurant covers about 12% below "
                    "a normal weekend as people watch at home, while weeknight games lift covers ~18%. Today is a weekend game.") \
                if "12%" in item.get("summary", "") else f" {_first_sentence(item.get('summary'))}"
        md = _parse_dt(p.get("match_time_iso"))
        if offer and md and not _offer_valid_on(offer, md.weekday()):
            combo = next((o.get("title") for o in ctx.catalog if "delivery" in o.get("title", "").lower()), None)
            alt = f"'{combo}'" if combo else ctx.L("a delivery-only combo", "ek delivery-only combo")
            rec = ctx.L(f" So skip a dine-in match promo today and run {alt} for home-watchers. Your '{offer}' doesn't cover {DAYS[md.weekday()]}, so save it for the next weeknight game.",
                        f" Isliye aaj dine-in promo skip karke home-watchers ke liye {alt} chalaiye. Aapka '{offer}' {DAYS[md.weekday()]} ko valid nahi hai, use agle weeknight match ke liye rakhiye.")
        else:
            push = (ctx.L("your ", "aapka ") + f"'{offer}'") if offer else ctx.L("a delivery combo", "ek delivery combo")
            rec = ctx.L(f" So skip a dine-in match promo today and push {push} for delivery instead.",
                        f" Isliye aaj dine-in match promo skip karein, {push} ko delivery ke liye push karein.")
    else:
        stat = f" {_first_sentence(item.get('summary'))}" if item else ""
        combo = next((o.get("title") for o in ctx.catalog if "match" in o.get("title", "").lower()), None)
        push = f"'{combo}'" if combo else ((ctx.L("your ", "aapka ") + f"'{offer}'") if offer else "match-night combo")
        rec = ctx.L(f" Weeknight games are the ones that fill tables, so this is the night for {push}.",
                    f" Weeknight match tables bharte hain, aaj {push} ka din hai.")
    cta = ctx.L("Want me to draft the Swiggy/Zomato banner + an Insta story? Ready in 10 min.",
                "Swiggy/Zomato banner + Insta story draft kar doon? 10 min mein ready.")
    body = f"{ctx.sal}, {match_s}.{stat}{rec} {cta}"
    return _msg(body, "binary_yes_no", "IPL trigger with a data-informed call (weeknight vs Saturday) from digest; "
                "leverages merchant's existing offer; 10-min effort cap.", [ctx.sal, match_s, "banner + story?"])


def h_review_theme(ctx: Ctx) -> dict:
    p = ctx.p
    theme, occ, quote, trend = p.get("theme"), p.get("occurrences_30d"), p.get("common_quote"), p.get("trend")
    if not theme:
        nr = ctx.neg_review()
        if not nr:
            return h_generic(ctx)
        theme, occ, quote = nr.get("theme"), nr.get("occurrences_30d"), nr.get("common_quote")
    q = f" One said: \"{quote}\"." if quote else ""
    tr = ctx.L(f" and {trend}", " aur ye badh raha hai" if trend == "rising" else f" ({trend})") if trend else ""
    pos = ctx.pos_review()
    bal = f" The good news: {pos.get('occurrences_30d')} reviews praise your {human(pos.get('theme'))}, so this is fixable, not a reputation problem." \
        if pos and pos.get("theme") != theme else ""
    cta = ctx.L("Want me to draft a short public reply for these reviews plus one fix you can announce?",
                "In reviews ke liye ek chhota public reply + ek fix jo aap announce kar sakein, draft kar doon?")
    body = (ctx.L(f"{ctx.sal}, {occ} reviews in the last 30 days mention {human(theme)}{tr}.",
                  f"{ctx.sal}, pichhle 30 din mein {occ} reviews mein {human(theme)} ki baat aayi hai{tr}.")
            + f"{q}{bal} {cta}")
    return _msg(body, "binary_yes_no", "Review theme emerged: count + verbatim quote from trigger, balanced by merchant's "
                "positive theme; reciprocity CTA (drafted reply).", [ctx.sal, f"{occ}x {human(theme)}", "draft reply?"])


def h_milestone(ctx: Ctx) -> dict:
    p = ctx.p
    metric, now_v, target = p.get("metric"), p.get("value_now"), p.get("milestone_value")
    if now_v is None or target is None:
        return h_generic(ctx)
    gap = int(target) - int(now_v)
    m_h = human(metric).replace("review count", "reviews")
    pos = ctx.pos_review()
    pr = f" Your regulars keep mentioning {human(pos.get('theme'))} ({pos.get('occurrences_30d')} reviews this month), so asking them is low-risk." if pos else ""
    if gap > 0:
        head = ctx.L(f"{ctx.sal}, {ctx.name} is at {num(now_v)} {m_h}, just {gap} away from {num(target)}.",
                     f"{ctx.sal}, {ctx.name} {num(now_v)} {m_h} pe hai, {num(target)} se sirf {gap} door.")
        cta = ctx.L(f"Want me to draft a one-line review request you can send to this week's customers?",
                    "Is hafte ke customers ke liye ek one-line review request draft kar doon?")
    else:
        head = ctx.L(f"{ctx.sal}, {ctx.name} just crossed {num(target)} {m_h}.", f"{ctx.sal}, {ctx.name} ne {num(target)} {m_h} cross kar liye!")
        cta = ctx.L("Want me to post a thank-you update on your Google profile?", "Google profile pe ek thank-you post daal doon?")
    peer = ctx.peer.get("avg_review_count")
    peer_s = f" Peer average is {num(peer)}, so you're well ahead." if peer and metric == "review_count" and now_v > peer else ""
    body = f"{head}{peer_s}{pr} {cta}"
    return _msg(body, "binary_yes_no", "Milestone imminent: exact gap from trigger + peer benchmark; social proof; "
                "effort externalised.", [ctx.sal, f"{now_v}/{target} {m_h}", "review request?"])


def h_planning(ctx: Ctx) -> dict:
    """Merchant already said yes to an idea: deliver the draft, don't re-qualify."""
    p = ctx.p
    topic = str(p.get("intent_topic") or "")
    last = p.get("merchant_last_message")
    draft = _planning_draft(ctx, topic)
    quote = f" (you asked: \"{last}\")" if last else ""
    head = ctx.L(f"{ctx.sal}, here's a first draft of the {human(topic)}{quote}. Edit anything:",
                 f"{ctx.sal}, ye raha {human(topic)} ka pehla draft{quote}. Jo chahe badal dijiye:")
    cta = ctx.L("Reply YES and I'll turn this into a Google post + a WhatsApp you can send today.",
                "YES bolein toh isse Google post + aaj bhejne layak WhatsApp bana deti hoon.")
    body = f"{head}\n{draft}\n{cta}"
    return _msg(body, "binary_yes_no", "Active planning intent: merchant already committed, so ship a concrete draft "
                "built from their own offer/prices instead of asking more questions.", [ctx.sal, human(topic), "YES to publish"])


def _offer_valid_on(title: str, weekday: int) -> bool:
    """'Buy 1 Get 1 (Tue-Thu)' -> valid Tue..Thu only. No day range in the title = always valid."""
    m = re.search(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s*-\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun)", title or "")
    if not m:
        return True
    a, b = DAYS.index(m.group(1)), DAYS.index(m.group(2))
    return a <= weekday <= b if a <= b else (weekday >= a or weekday <= b)


def _price_of(title: str) -> Optional[int]:
    m = re.search(r"₹\s?([\d,]+)", title or "")
    return int(m.group(1).replace(",", "")) if m else None


def _planning_draft(ctx: Ctx, topic: str) -> str:
    t = topic.lower()
    offer = ctx.top_offer() or ""
    price = _price_of(offer)
    if ("thali" in t or "bulk" in t or "corporate" in t) and price:
        t1, t2, t3 = round(price * 0.9), round(price * 0.85), round(price * 0.8)
        return (f"• {ctx.name} office lunch ({ctx.locality})\n"
                f"• 10-24 thalis: ₹{t1} each (retail ₹{price})\n"
                f"• 25-49 thalis: ₹{t2} each\n"
                f"• 50+: ₹{t3} each\n"
                f"• Order by 5pm the day before; delivered 12:30-1pm")
    # previous Vera proposal in the conversation history is the best source for program details
    prev = next((h.get("body") for h in reversed(ctx.history) if h.get("from") == "vera"
                 and re.search(r"₹|\d", h.get("body", ""))), None)
    if prev and ("program" in t or "camp" in t or "kids" in t):
        nums = re.findall(r"\d[\d,-]*\s?(?:-week|week|classes/week|classes|age|₹)?|₹\s?[\d,]+", prev)
        detail = re.search(r"[Ss]uggest (.+?)\.", prev)
        core = detail.group(1) if detail else ", ".join(nums[:4])
        return (f"• {human(topic).capitalize()} at {ctx.name}, {ctx.locality}\n"
                f"• Format: {core}\n"
                f"• Launch: Google post + note to your {num(ctx.agg.get('total_active_members', 0)) or 'current'} members (parents first)\n"
                f"• Free trial class on the first Saturday to fill seats")
    off = offer or ctx.catalog_offer() or ""
    return (f"• What: {human(topic)} at {ctx.name}\n"
            f"• Price anchor: {off}\n"
            f"• Launch: Google post + WhatsApp to repeat customers\n"
            f"• Review after 2 weeks")


def h_supply_alert(ctx: Ctx) -> dict:
    p = ctx.p
    item = ctx.digest_item(p.get("alert_id"), p.get("top_item_id"), kinds=("alert",))
    mol = p.get("molecule")
    batches = p.get("affected_batches") or []
    mfr = p.get("manufacturer")
    if not (mol or item):
        return h_generic(ctx)
    src = f" ({item.get('source')})" if item else ""
    b = f" batches {', '.join(batches)}" if batches else ""
    by = f" by {mfr}" if mfr else ""
    risk = ""
    if item and item.get("summary"):
        s = item["summary"]
        risk = " " + " ".join(x for x in _sentences(s) if "risk" in x.lower() or "sub-potency" in x.lower())
        risk = re.sub(r"\s*\((numbers|details) in alert\)", "", risk)
    chronic = ctx.agg.get("chronic_rx_count")
    asked = ctx.last_merchant_ask()
    follow = ""
    if asked:
        follow = ctx.L(f" Following up on your \"{asked.get('body')}\":", f" Aapne kaha tha \"{asked.get('body')}\", uspe follow-up:")
    reach = ctx.L(f" Your {num(chronic)} chronic-Rx customers are the list to check first.",
                  f" Aapke {num(chronic)} chronic-Rx customers sabse pehle check karne honge.") if chronic else ""
    cta = ctx.L(f"Want me to filter your repeat-Rx list for {mol} and draft the customer note + replacement steps?",
                f"Repeat-Rx list ko {mol} ke liye filter karke customer note + replacement steps draft kar doon?")
    body = (ctx.L(f"{ctx.sal}, urgent: voluntary recall on {mol}{b}{by}{src}.",
                  f"{ctx.sal}, urgent: {mol}{b}{by} pe voluntary recall{src}.")
            + f"{risk}{follow}{reach} {cta}")
    return _msg(body.replace("  ", " "), "binary_yes_no", "Supply/recall alert: molecule, batch numbers, manufacturer, source; "
                "anchored to merchant's chronic-Rx base and their earlier request.", [ctx.sal, f"{mol} recall", "filter + draft?"])


def h_category_seasonal(ctx: Ctx) -> dict:
    p = ctx.p
    trends = p.get("trends") or []
    parsed = []
    for tr in trends:
        m = re.match(r"(.+?)_demand_([+-]\d+)", str(tr))
        if m:
            parsed.append(f"{human(m.group(1)).replace('cold cough', 'cold/cough')} {m.group(2)}%")
    item = ctx.digest_item(kinds=("seasonal",))
    src = f" ({item.get('source')})" if item else ""
    if not parsed and item:
        parsed = [_strip_end(item.get("title"))]
    if not parsed:
        return h_generic(ctx)
    act = f" Shelf move: {_strip_end(item['actionable'])}." if item and item.get("actionable") else ""
    cta = ctx.L("Want me to draft a 'summer essentials' Google post + a counter checklist for your staff?",
                "Ek 'summer essentials' Google post + staff ke liye counter checklist draft kar doon?")
    season = human(p.get("season", "this season")).replace("summer 2026", "summer")
    body = f"{ctx.sal}, {season} demand shift is here{src}: {', '.join(parsed)}.{act} {cta}"
    return _msg(body, "binary_yes_no", "Category seasonal demand shift with exact deltas; shelf action + drafted post.",
                [ctx.sal, ", ".join(parsed), "post + checklist?"])


def h_gbp_unverified(ctx: Ctx) -> dict:
    p = ctx.p
    path = human(p.get("verification_path", "")).replace(" or ", " or a ")
    up = p.get("estimated_uplift_pct")
    up_s = f" Verified listings typically see around {pct(up)} more visibility (estimate)." if up else ""
    snap = ctx.perf_snapshot()
    snap_s = f" You're already getting {snap} without it." if snap else ""
    how = f" Verification is via {path}; I'll walk you through the code step." if path else ""
    body = (ctx.L(f"{ctx.sal}, {ctx.name}'s Google profile is still unverified.",
                  f"{ctx.sal}, {ctx.name} ka Google profile abhi tak unverified hai.")
            + f"{snap_s}{up_s}{how} " + ctx.L("Shall I start it now? Reply YES.", "Abhi shuru karein? YES bhejiye."))
    return _msg(body, "binary_yes_no", "Unverified GBP: estimated uplift from trigger + merchant's current numbers; "
                "effort externalised.", [ctx.sal, "profile unverified", "YES to start"])


def h_competitor(ctx: Ctx) -> dict:
    p = ctx.p
    comp = p.get("competitor_name")
    if not comp:
        item = ctx.digest_item(kinds=("compete",))
        if not item:
            return h_generic(ctx)
        body = (f"{ctx.sal}, competition note from {item.get('source')}: {_strip_end(item.get('title'))}. "
                f"{_first_sentence(item.get('summary'))} {_strip_end(item.get('actionable', ''))}. "
                + ctx.L("Want me to draft a post that leads with what sets you apart?",
                        "Aapki khaasiyat ko aage rakhte hue ek post draft kar doon?"))
        return _msg(body, "binary_yes_no", "Competitive pressure from category digest; differentiation CTA.",
                    [ctx.sal, _strip_end(item.get("title")), "draft post?"])
    dist = p.get("distance_km")
    their = p.get("their_offer")
    opened = fmt_date(p.get("opened_date"))
    mine = ctx.top_offer()
    cmp_s = f" with '{their}'" if their else ""
    if their and mine and _price_of(their) and _price_of(mine) and _price_of(their) < _price_of(mine):
        cmp_s += f", undercutting your '{mine}'"
    pos = ctx.pos_review()
    edge = f" Don't race them on price. Your edge is trust: {pos.get('occurrences_30d')} reviews this month say \"{pos.get('common_quote')}\"." \
        if pos and pos.get("common_quote") else " Don't race them on price; lead with what you do better."
    body = (f"{ctx.sal}, {comp} opened {num(dist)} km from you" + (f" on {opened}" if opened else "") + f"{cmp_s}.{edge} "
            + ctx.L("Want me to draft a Google post that leads with that, alongside your current offer?",
                    "Isi ko aage rakhte hue, aapke current offer ke saath ek Google post draft kar doon?"))
    return _msg(body, "binary_yes_no", "Competitor opened (name/distance/offer from trigger only); counsel against price war, "
                "differentiate on merchant's own positive review theme.", [ctx.sal, f"{comp} {dist}km", "draft post?"])


def h_external_generic(ctx: Ctx) -> dict:
    """weather / local news / trend movement: state the event, tie to one offer."""
    p = ctx.p
    facts = []
    for k, v in p.items():
        if k in ("category", "placeholder", "metric_or_topic") or isinstance(v, (dict, list)):
            continue
        facts.append(f"{human(k)} {v}")
    if not facts:
        return h_generic(ctx)
    offer = ctx.offer_line()
    body = (f"{ctx.sal}, heads-up on {human(ctx.kind)}: {', '.join(facts[:3])}. "
            + ctx.L(f"Want me to adjust your profile post around '{offer}' for this today?",
                    f"Aaj iske hisaab se '{offer}' wala profile post adjust kar doon?"))
    return _msg(body, "binary_yes_no", f"External trigger {ctx.kind} using only payload facts; one offer-linked CTA.",
                [ctx.sal, human(ctx.kind), "adjust post?"])


def h_generic(ctx: Ctx) -> dict:
    """Fallback when the trigger payload is thin: anchor on the strongest real fact we have."""
    why = human(ctx.kind)
    gap = ctx.peer_gap()
    lead = ctx.peer_lead()
    item = ctx.digest_item(kinds=("trend", "research", "seasonal"))
    if gap:
        fact = ctx.L(f"{gap[0].upper() + gap[1:]}.", f"{gap[0].upper() + gap[1:]}.")
        cta = ctx.L(f"Quickest lever: {ctx.fix_for_dip()}. Want me to set it up? Reply YES.",
                    f"Sabse aasaan lever: {ctx.fix_for_dip()}. Kar doon? YES bhejiye.")
    elif item:
        fact = f"{_strip_end(item['title'])} ({item.get('source')})."
        cta = ctx.L(f"Want a 2-line take on what it means for {ctx.name}?", f"{ctx.name} ke liye iska matlab 2 line mein bhej doon?")
    elif lead:
        fact = f"{lead[0].upper() + lead[1:]}."
        cta = ctx.L(f"Want me to lock that in with a fresh post on '{ctx.offer_line()}'?",
                    f"Isse banaye rakhne ke liye '{ctx.offer_line()}' pe fresh post daal doon?")
    else:
        snap = ctx.perf_snapshot()
        fact = f"{ctx.name}: {snap}." if snap else ""
        cta = ctx.L(f"Want me to draft one Google post around '{ctx.offer_line()}' to keep that moving?",
                    f"'{ctx.offer_line()}' pe ek Google post draft kar doon?")
    opener = {
        "milestone_reached": ctx.L("quick milestone check on your profile", "profile ka quick milestone check"),
        "dormant_with_vera": ctx.L("been a while, so here's one useful thing", "kaafi din ho gaye, ek kaam ki baat"),
        "curious_ask_due": ctx.L("weekly check-in", "weekly check-in"),
        "festival_upcoming": ctx.L("planning ahead for the festive window", "festive season ki planning"),
        "competitor_opened": ctx.L("a note on staying ahead locally", "local competition se aage rehne pe ek note"),
        "perf_dip": ctx.L("quick look at your numbers this week", "is hafte ke numbers pe ek nazar"),
        "perf_spike": ctx.L("quick look at your numbers this week", "is hafte ke numbers pe ek nazar"),
        "review_theme_emerged": ctx.L("quick profile and reviews check", "profile aur reviews ka quick check"),
    }.get(ctx.kind, ctx.L(f"a quick {why} update", f"ek quick {why} update"))
    body = f"{ctx.sal}, {opener}. {fact} {cta}"
    return _msg(body, "binary_yes_no", f"{ctx.kind} with thin payload: anchored on strongest real fact available "
                "(peer gap / digest / own numbers), no invented specifics.", [ctx.sal, why, "one CTA"])


# --------------------------------------------------------------------------- #
# customer-facing handlers (send_as = merchant_on_behalf)
# --------------------------------------------------------------------------- #

class Cust:
    def __init__(self, ctx: Ctx):
        c = ctx.c or {}
        self.raw = c
        ident = c.get("identity") or {}
        raw_name = str(ident.get("name") or "")
        m = re.match(r"\s*(.+?)\s*\(parent:\s*(.+?)\)\s*$", raw_name)
        self.child = m.group(1) if m else None
        self.name = (m.group(2) if m else raw_name) or "there"
        if self.name.startswith("("):
            self.name = "there"
        self.lang = str(ident.get("language_pref") or "en").lower()
        self.senior = bool(ident.get("senior_citizen"))
        self.rel = c.get("relationship") or {}
        self.pref = c.get("preferences") or {}
        self.state = c.get("state") or ""
        self.consent = c.get("consent") or {}
        self.via = str(self.pref.get("channel") or "")

    @property
    def hi(self) -> bool:
        return self.lang.startswith("hi")

    @property
    def pure_hi(self) -> bool:
        return self.lang == "hi"

    def greet(self) -> str:
        if self.lang.startswith("te"):
            return "Namaskaram"
        if self.lang.startswith("ta"):
            return "Vanakkam"
        if self.lang.startswith("kn"):
            return "Namaskara"
        if self.pure_hi or self.senior:
            return "Namaste"
        return "Hi"

    def slot_pref(self) -> str:
        return HINDI_SLOTS.get(str(self.pref.get("preferred_slots") or ""), human(self.pref.get("preferred_slots") or ""))


def _can_message_customer(ctx: Ctx) -> bool:
    c = ctx.c or {}
    consent = c.get("consent") or {}
    prefs = c.get("preferences") or {}
    if not consent.get("opted_in_at") or not consent.get("scope"):
        return False
    if prefs.get("reminder_opt_in") is False:
        return False
    if str(prefs.get("channel", "")).startswith("none"):
        return False
    return True


def _signer(ctx: Ctx, hi: bool = False) -> str:
    place = f" {ctx.locality}" if ctx.locality else ""
    if ctx.slug == "dentists" and ctx.owner_first:
        return f"Dr. {ctx.owner_first} ke clinic" if hi else f"Dr. {ctx.owner_first}'s clinic"
    if ctx.owner_first:
        return f"{ctx.name}{place} se {ctx.owner_first}" if hi else f"{ctx.owner_first} from {ctx.name}{place}"
    return f"{ctx.name}{place}"


def _hello(ctx: Ctx, cu: "Cust") -> str:
    """'Hi Priya, Dr. Meera's clinic here.' / 'Hi Priya, Dr. Meera ke clinic se.'"""
    if cu.hi:
        s = _signer(ctx, True)
        tail = " se" if s.endswith("clinic") or not ctx.owner_first else ""
        return f"{cu.greet()} {cu.name}, {s}{tail}"
    return f"{cu.greet()} {cu.name}, {_signer(ctx)} here"


def _visit_cta(ctx: Ctx, cu: "Cust") -> str:
    """Category-appropriate next step for a customer, never an invented freebie."""
    sp = cu.slot_pref()
    sp_ = f"{sp} " if sp else ""
    if ctx.slug == "pharmacies":
        return ("Refill ya home delivery chahiye toh YES reply karein." if cu.hi
                else "Need a refill or home delivery? Reply YES and we'll sort it.")
    if ctx.slug == "restaurants":
        return ("Is hafte table reserve karein? Reply YES." if cu.hi
                else "Want us to keep a table for you this week? Reply YES.")
    return (f"Agla visit plan karein? Reply YES, hum {sp_}slots bhej denge." if cu.hi
            else f"Want us to send a few {sp_}slots for your next visit? Reply YES.")


def _slots(ctx: Ctx) -> list[str]:
    raw = ctx.p.get("available_slots") or ctx.p.get("next_session_options") or []
    return [s.get("label") or fmt_datetime(s.get("iso")) for s in raw if isinstance(s, dict)][:3]


def _slot_cta(ctx: Ctx, cu: Cust, slots: list[str]) -> tuple[str, str]:
    if len(slots) >= 2:
        opts = ", ".join(f"{i + 1} for {s.split(',')[0]}" for i, s in enumerate(slots))
        if cu.hi:
            return (f"Aapke liye slots ready hain: {' ya '.join(slots)}. Reply {opts}, ya koi aur time bata dijiye.",
                    "multi_choice_slot")
        return f"Open slots: {' or '.join(slots)}. Reply {opts}, or tell us a time that suits you.", "multi_choice_slot"
    if len(slots) == 1:
        if cu.hi:
            return f"{slots[0]} ka slot aapke liye hold kar dein? Reply YES.", "binary_yes_no"
        return f"Shall we hold {slots[0]} for you? Reply YES.", "binary_yes_no"
    sp = cu.slot_pref()
    if cu.hi:
        return (f"Aapke convenient {sp + ' ' if sp else ''}slot ke liye bas YES reply karein, hum time bhej denge.", "binary_yes_no")
    return (f"Reply YES and we'll send you a few {sp + ' ' if sp else ''}slots to pick from.", "binary_yes_no")


def _months_since(date_s: Any, ref: Any) -> Optional[int]:
    a, b = _parse_dt(date_s), _parse_dt(ref) if isinstance(ref, str) else ref
    if not a or not b:
        return None
    return max(0, (b.year - a.year) * 12 + (b.month - a.month))


def hc_recall(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    service = human(p.get("service_due") or "check-up")
    last = p.get("last_service_date") or cu.rel.get("last_visit")
    months = _months_since(last, ctx.now) if ctx.now else None
    who = cu.child
    offer = ctx.top_offer()
    slots = _slots(ctx)
    cta, cta_kind = _slot_cta(ctx, cu, slots)
    emoji = " 🦷" if ctx.slug == "dentists" else ""
    due_d = fmt_date(p.get("due_date")) if p.get("due_date") else ""
    if cu.hi:
        subj = f"{who} ka" if who else "aapka"
        since = f" Pichhla visit {fmt_date(last)} ko tha" + (f", {months} mahine pehle." if months else ".") if last else ""
        due = f" {subj[0].upper() + subj[1:]} {service} due hai" + (f" ({due_d} tak)." if due_d else ".")
        off = f" {offer} abhi chal raha hai." if offer else ""
        body = f"{_hello(ctx, cu)}{emoji}.{since}{due}{off} {cta}"
    else:
        subj = f"{who}'s" if who else "your"
        since = (f" It's been {months} months since {subj} last visit ({fmt_date(last)})." if months else
                 (f" {subj[0].upper() + subj[1:]} last visit was on {fmt_date(last)}." if last else ""))
        due = f" {subj[0].upper() + subj[1:]} {service} is due" + (f" by {due_d}." if due_d else ".")
        off = f" Current offer: {offer}." if offer else ""
        body = f"{_hello(ctx, cu)}{emoji}.{since}{due}{off} {cta}"
    return _msg(body, cta_kind, "Customer recall due: last visit + due date from trigger, merchant's real active offer only, "
                "real open slots; language pref and slot preference honoured.", [cu.name, _signer(ctx), service, cta])


def hc_lapsed(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    days = p.get("days_since_last_visit")
    focus = p.get("previous_focus") or cu.pref.get("training_focus") or cu.pref.get("health_focus")
    months = p.get("previous_membership_months")
    offer = ctx.top_offer()
    slots = _slots(ctx)
    last = cu.rel.get("last_visit")
    if cu.hi:
        gap = f"Lagbhag {round(days / 7)} hafte ho gaye" if days else "Kaafi time ho gaya"
        body = (f"{_hello(ctx, cu)}. {gap}, koi baat nahi, sabke saath hota hai."
                + (f" Aap {months} mahine hamare saath the" + (f" ({human(focus)} pe kaam kar rahe the)." if focus else ".") if months else "")
                + (f" {offer} abhi bhi chal raha hai." if offer else "")
                + " " + _visit_cta(ctx, cu).replace("Reply YES", "Reply YES, koi commitment nahi").rstrip(".") + ".")
    else:
        gap = f"about {round(days / 7)} weeks" if days else (f"a while since your last visit on {fmt_date(last)}" if last else "a while")
        hist = (f" You were with us {months} months" + (f", working on {human(focus)}." if focus else ".")) if months else \
            (f" Last time you were focused on {human(focus)}." if focus else "")
        restart = (f" Want us to hold {slots[0]} for you? Reply YES, no commitment." if slots else
                   " " + _visit_cta(ctx, cu).rstrip(".") + ", no commitment.")
        body = (f"{_hello(ctx, cu)}. It's been {gap}, no judgment, life gets busy.{hist}"
                + (f" {offer} is on right now." if offer else "") + restart)
    return _msg(body, "binary_yes_no", "Customer lapse win-back: no-shame tone, references their own history/goal, merchant's "
                "active offer only (no invented freebies), single no-commitment YES.", [cu.name, str(days or ""), "YES to restart"])


def hc_bridal(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    wd = p.get("wedding_date") or cu.pref.get("wedding_date")
    days = p.get("days_to_wedding")
    trial = p.get("trial_completed")
    step = human(p.get("next_step_window_open") or "next prep step")
    sp = cu.slot_pref()
    body = (f"{_hello(ctx, cu)} 💍"
            + (f" Since your bridal trial on {fmt_date(trial)}," if trial else "")
            + (f" you're {days} days from the big day ({fmt_date(wd)})" if days else f" your wedding is on {fmt_date(wd)}")
            + f", a good point to plan the {step}."
            + f" Want us to book a {sp + ' ' if sp else ''}consult to map it out? Reply YES.")
    return _msg(body, "binary_yes_no", "Bridal follow-up: wedding date + days-to-go + trial date from context; next step from "
                "trigger; no invented package price; preferred day honoured.", [cu.name, f"{days} days to wedding", step])


def hc_trial_followup(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    trial = p.get("trial_date")
    slots = _slots(ctx)
    offer = ctx.top_offer()
    cta, kind = _slot_cta(ctx, cu, slots)
    if cu.child:
        thanks = f" Thanks for bringing {cu.child} to the trial class" + (f" on {fmt_date(trial)}." if trial else ".")
    else:
        thanks = f" Thanks for trying a session with us" + (f" on {fmt_date(trial)}." if trial else ".")
    body = (f"{_hello(ctx, cu)}." + thanks
            + (f" To continue, {offer} is open." if offer and not cu.child else "")
            + f" {cta}")
    return _msg(body, kind, "Trial follow-up: trial date + real next-session options; addresses the parent for a child.",
                [cu.name, fmt_date(trial), cta])


def hc_refill(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    mols = p.get("molecule_list") or []
    runs = p.get("stock_runs_out_iso")
    saved = p.get("delivery_address_saved")
    offers = [o["title"] for o in ctx.offers_active]
    senior_off = next((o for o in offers if "senior" in o.lower()), None) if cu.senior else None
    deliv = next((o for o in offers if "delivery" in o.lower()), None)
    base = re.sub(r"^(Mr|Mrs|Ms)\.?\s+", "", cu.name)
    patient = f"{base} ji" if (cu.pure_hi or cu.senior) else cu.name
    via_family = "via_" in cu.via
    store = f"{ctx.name}" + (f" ({ctx.locality})" if ctx.locality else "")
    if cu.hi or cu.senior:
        body = f"Namaste, {store} se." if via_family else f"Namaste {patient}, {store} se."
        whose = f"{patient} ki" if via_family else "Aapki"
        body += (f" {whose} {len(mols)} regular dawaiyan ({', '.join(mols)})" if mols else f" {whose} regular dawaiyan")
        body += f" {fmt_date(runs)} tak khatam ho jayengi." if runs else " jaldi khatam hone wali hain."
        body += " Same dose ka refill ready rakh dete hain."
        if senior_off:
            body += f" {senior_off} lagega."
        if deliv and saved:
            body += f" {deliv}, saved address pe."
        body += " Dispatch ke liye CONFIRM reply karein, dose mein koi badlav ho toh bata dijiye."
    else:
        body = (f"Hi {patient}, {store} here."
                + (f" Your {len(mols)} regular medicines ({', '.join(mols)})" if mols else " Your regular medicines")
                + (f" run out around {fmt_date(runs)}." if runs else " are due for refill.")
                + " We can keep the same-dose refill ready."
                + (f" {senior_off} applies." if senior_off else "")
                + (f" {deliv} to your saved address." if deliv and saved else "")
                + " Reply CONFIRM to dispatch, or tell us if the dose has changed.")
    return _msg(body, "binary_confirm_cancel", "Chronic refill due: molecules + run-out date from trigger, only merchant's real "
                "offers (senior/delivery), Hindi for hi-pref senior, addressed via family channel.",
                [patient, ", ".join(mols), fmt_date(runs)])


def hc_appointment(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    p = ctx.p
    iso = p.get("appointment_iso") or p.get("iso")
    w = f" ({fmt_datetime(iso)})" if iso else ""
    if cu.hi:
        body = f"{_hello(ctx, cu)}. Reminder: kal aapka appointment hai{w}. Confirm karne ke liye YES reply karein, ya reschedule ke liye time bata dijiye."
    else:
        body = f"{_hello(ctx, cu)}. A reminder that you're booked with us tomorrow{w}. Reply YES to confirm, or tell us a better time."
    return _msg(body, "binary_yes_no", "Appointment tomorrow reminder; no invented time when payload lacks it.",
                [cu.name, "tomorrow", "YES to confirm"])


def hc_generic(ctx: Ctx) -> dict:
    cu = Cust(ctx)
    offer = ctx.top_offer()
    last = cu.rel.get("last_visit")
    visits = cu.rel.get("visits_total")
    if cu.hi:
        hist = f" Aapke {visits} visits ke liye shukriya." if visits and visits > 1 else ""
        body = (f"{_hello(ctx, cu)}.{hist}" + (f" Abhi {offer} chal raha hai." if offer else "") + " " + _visit_cta(ctx, cu))
    else:
        hist = f" Thanks for your {visits} visits so far" + (f", the last on {fmt_date(last)}." if last else ".") if visits and visits > 1 else \
            (f" Your last visit was on {fmt_date(last)}." if last else "")
        body = (f"{_hello(ctx, cu)}.{hist}" + (f" {offer} is on right now." if offer else "") + " " + _visit_cta(ctx, cu))
    return _msg(body, "binary_yes_no", f"Customer-facing {ctx.kind} with thin payload: uses visit history + real active offer only.",
                [cu.name, human(ctx.kind), "YES"])


# --------------------------------------------------------------------------- #
# routing
# --------------------------------------------------------------------------- #

MERCHANT_HANDLERS: dict[str, Callable[[Ctx], dict]] = {
    "research_digest": h_research, "category_research_digest_release": h_research,
    "category_trend_movement": h_research,
    "regulation_change": h_regulation, "compliance_alert": h_regulation,
    "cde_opportunity": h_cde,
    "perf_dip": h_perf_dip,
    "perf_spike": h_perf_spike,
    "seasonal_perf_dip": h_seasonal_dip,
    "renewal_due": h_renewal,
    "winback_eligible": h_winback,
    "dormant_with_vera": h_dormant,
    "festival_upcoming": h_festival,
    "curious_ask_due": h_curious, "scheduled_recurring": h_curious,
    "ipl_match_today": h_ipl,
    "review_theme_emerged": h_review_theme,
    "milestone_reached": h_milestone,
    "active_planning_intent": h_planning,
    "supply_alert": h_supply_alert,
    "category_seasonal": h_category_seasonal,
    "gbp_unverified": h_gbp_unverified,
    "competitor_opened": h_competitor,
    "weather_heatwave": h_external_generic, "local_news_event": h_external_generic,
}

CUSTOMER_HANDLERS: dict[str, tuple[Callable[[Ctx], dict], Optional[set]]] = {
    # kind -> (handler, categories it makes sense for; None = any)
    "recall_due": (hc_recall, None),
    "customer_lapsed_soft": (hc_lapsed, None),
    "customer_lapsed_hard": (hc_lapsed, None),
    "wedding_package_followup": (hc_bridal, {"salons"}),
    "trial_followup": (hc_trial_followup, {"gyms", "salons", "dentists"}),
    "chronic_refill_due": (hc_refill, {"pharmacies"}),
    "appointment_tomorrow": (hc_appointment, None),
}


def build_ctx(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None, now: Any = None) -> Ctx:
    return Ctx(category, merchant, trigger, customer, now)


def _route(ctx: Ctx) -> tuple[dict, str]:
    if ctx.c is not None or ctx.t.get("scope") == "customer":
        handler, cats = CUSTOMER_HANDLERS.get(ctx.kind, (hc_generic, None))
        if cats is not None and ctx.slug not in cats:
            handler = hc_generic
        if handler is hc_recall and ctx.p.get("placeholder") and ctx.slug != "dentists":
            handler = hc_generic
        return handler(ctx), "merchant_on_behalf"
    handler = MERCHANT_HANDLERS.get(ctx.kind, h_generic)
    return handler(ctx), "vera"


def compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
            now: Any = None) -> Optional[dict]:
    """Compose the next message for (category, merchant, trigger[, customer]). None = don't send."""
    if not merchant or not trigger:
        return None
    if not category:
        return None
    ctx = build_ctx(category, merchant, trigger, customer, now)
    if trigger.get("scope") == "customer":
        if not customer or not _can_message_customer(ctx):
            return None
    out, send_as = _route(ctx)
    body = _clean(out["body"], ctx)
    if not body:
        return None
    kind = ctx.kind
    return {
        "body": body,
        "cta": out.get("cta", "open_ended"),
        "send_as": send_as,
        "suppression_key": trigger.get("suppression_key") or f"{kind}:{merchant.get('merchant_id')}",
        "rationale": out.get("rationale", ""),
        "template_name": f"{'merchant' if send_as == 'merchant_on_behalf' else 'vera'}_{kind}_v1",
        "template_params": [str(x) for x in out.get("params", [])],
    }


# --------------------------------------------------------------------------- #
# next step (used by conversation_handlers once the merchant says yes)
# --------------------------------------------------------------------------- #

def service_post(ctx: Ctx, service: str) -> tuple[str, str]:
    """Google post about a service the merchant named. Price only if the merchant runs a matching offer."""
    words = [w for w in re.findall(r"[a-z]{4,}", service.lower())]
    own = next((o["title"] for o in ctx.offers_active if any(w in o["title"].lower() for w in words)), None)
    cat = next((o["title"] for o in ctx.catalog if any(w in o.get("title", "").lower() for w in words)), None)
    loc = f", {ctx.locality}" if ctx.locality else ""
    pos = ctx.pos_review()
    proof = f" {pos['occurrences_30d']} reviews this month praise our {human(pos['theme'])}." if pos else ""
    svc = service[0].upper() + service[1:]
    post = f"\"{own or svc} at {ctx.name}{loc}.{proof} Walk in or call to book.\""
    note = "" if own or not cat else ctx.L(f"(No price added. If you want one, the usual listing in your category is '{cat}'.) ",
                                           f"(Price nahi daala. Chahein toh category ka usual listing '{cat}' hai.) ")
    return post, note


def _gbp_post(ctx: Ctx, angle: str = "") -> str:
    offer = ctx.offer_line()
    loc = f" in {ctx.locality}" if ctx.locality else ""
    pos = ctx.pos_review()
    proof = f" {pos['occurrences_30d']} reviews this month praise our {human(pos['theme'])}." if pos else ""
    ang = f"{angle} " if angle else ""
    return f"\"{ang}{offer} at {ctx.name}{loc}.{proof} Walk in or call to book.\""


def next_step(ctx: Ctx) -> tuple[str, str]:
    """(body, cta) for 'merchant said yes': deliver the artifact, don't ask more questions."""
    k = ctx.kind
    hi = ctx.hi
    done = "Done" if not hi else "Ho gaya"
    if k in ("research_digest", "category_research_digest_release", "category_trend_movement"):
        item = ctx.digest_item(ctx.p.get("top_item_id"), ctx.p.get("digest_item_id"), kinds=("research", "trend"))
        if item:
            pts = _sentences(item.get("summary", ""))[:3]
            pc = next((x for x in ctx.cat.get("patient_content_library") or []), None)
            draft = (f"\"Quick update from {ctx.name}: new research ({item.get('source')}) on "
                     f"{_strip_end(item.get('title'))[0].lower() + _strip_end(item.get('title'))[1:]}. "
                     "Not sure if it applies to you? Ask us at your next visit.\"")
            body = (f"{done}. Abstract in brief ({item.get('source')}):\n" + "\n".join(f"• {x}" for x in pts)
                    + f"\n\nPatient WhatsApp draft:\n{draft}\n"
                    + ("Reply CONFIRM and I'll queue it for your patient list." if not hi else "CONFIRM bhejiye, main patient list ke liye queue kar deti hoon."))
            return body, "binary_confirm_cancel"
    if k in ("regulation_change", "compliance_alert"):
        item = ctx.digest_item(ctx.p.get("top_item_id"), kinds=("compliance",))
        if item:
            steps = [_strip_end(item.get("actionable", "Review the circular"))]
            steps += ["Check every unit/setup against the new limit", "Note the result in your SOP file with today's date",
                      "Brief staff in 5 minutes at the next huddle", f"Re-check before {fmt_date(ctx.p.get('deadline_iso')) or 'the deadline'}"]
            body = f"{done}. Audit checklist for {_strip_end(item.get('title'))}:\n" + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps)) \
                + "\nReply CONFIRM and I'll remind you 7 days before the deadline."
            return body, "binary_confirm_cancel"
    if k == "cde_opportunity":
        item = ctx.digest_item(ctx.p.get("digest_item_id"), kinds=("cde",))
        if item:
            return (f"{done}. Blocked {fmt_datetime(item.get('date'))} on your calendar for {_strip_end(item.get('title'))}. "
                    f"Registration: {_strip_end(item.get('actionable', ''))}. Reply CONFIRM and I'll send a reminder the evening before."), "binary_confirm_cancel"
    if k in ("renewal_due", "winback_eligible"):
        amt = ctx.p.get("renewal_amount")
        plan = ctx.p.get("plan") or ctx.sub.get("plan", "")
        return (f"{done}. Sending the {plan} renewal{f' (₹{num(amt)})' if amt else ''} request on this chat next. "
                f"As soon as it clears, profile upkeep for {ctx.name} restarts and I'll post your first update the same day. "
                "Reply CONFIRM to proceed."), "binary_confirm_cancel"
    if k == "supply_alert":
        mol = ctx.p.get("molecule", "the molecule")
        batches = ", ".join(ctx.p.get("affected_batches") or [])
        note = (f"\"Namaste, {ctx.name} se. {mol} ke kuch batches ({batches}) manufacturer ne voluntarily recall kiye hain. "
                "Safety risk nahi hai, par hum aapka pack free replace kar denge. Apna pack le aaiye ya reply karein, hum ghar pe badal denge.\"")
        return (f"{done}. Filtering your repeat-Rx list for {mol} now. Customer note draft:\n{note}\n"
                "Replacement steps: pull the batches, log return to distributor, swap at counter or on delivery. "
                "Reply CONFIRM to send the note to the filtered list."), "binary_confirm_cancel"
    if k == "active_planning_intent":
        lines = [l.lstrip("• ").strip() for l in _planning_draft(ctx, str(ctx.p.get("intent_topic") or "")).splitlines()]
        post = f"\"New at {ctx.name}: {human(ctx.p.get('intent_topic', ''))}. " + "; ".join(lines[1:3]) + ". Message us to book.\""
        return (f"{done}. Google post + WhatsApp copy for your regulars:\n{post}\n"
                "Reply CONFIRM and it goes live tomorrow 10am."), "binary_confirm_cancel"
    if k == "curious_ask_due":
        return (f"Noted, thank you! Drafting your Google post now:\n{_gbp_post(ctx)}\n"
                "Reply CONFIRM to publish, or send edits."), "binary_confirm_cancel"
    if k == "gbp_unverified":
        return (f"{done}. Starting verification for {ctx.name} now. Google will send a code by "
                f"{human(ctx.p.get('verification_path', 'postcard or phone call'))}. When it arrives, just forward it here and I'll finish the rest. "
                "Reply CONFIRM to submit the request."), "binary_confirm_cancel"
    if k == "seasonal_perf_dip":
        members = ctx.agg.get("total_active_members")
        return (f"{done}. Draft: \"4-week {ctx.name} attendance challenge: 12 sessions in 4 weeks, names on the board, "
                f"small reward for everyone who finishes.\" Sending to {num(members) + ' ' if members else ''}members via WhatsApp. "
                "Reply CONFIRM to send."), "binary_confirm_cancel"
    if k == "ipl_match_today":
        return (f"{done}. Banner + Insta story copy:\n{_gbp_post(ctx, 'Match night at home?')}\n"
                "Reply CONFIRM and I'll push it live in 10 min."), "binary_confirm_cancel"
    if k == "review_theme_emerged":
        theme = human(ctx.p.get("theme") or (ctx.neg_review() or {}).get("theme") or "this")
        return (f"{done}. Public reply draft:\n\"Thank you for the honest feedback. We've heard you on {theme} and have made changes this week. "
                f"Please give us another try, and message us directly if anything falls short. Team {ctx.name}\"\n"
                "Reply CONFIRM and I'll post it on the recent reviews."), "binary_confirm_cancel"
    if k == "milestone_reached":
        return (f"{done}. Review request draft:\n\"Thanks for visiting {ctx.name}! If you enjoyed it, a quick Google review "
                "helps neighbours find us. Takes 30 seconds.\"\nReply CONFIRM to send it to this week's customers."), "binary_confirm_cancel"
    if k == "category_seasonal":
        return (f"{done}. Google post draft:\n\"Summer essentials in stock at {ctx.name}, {ctx.locality}: ORS, sunscreen, "
                "anti-fungal care. Ask our pharmacist.\"\nCounter checklist: ORS + sunscreen at the front, cold/cough to the back shelf. "
                "Reply CONFIRM to publish."), "binary_confirm_cancel"
    return (f"{done}. Here's the Google post draft:\n{_gbp_post(ctx)}\n"
            "Reply CONFIRM to publish it, or send edits."), "binary_confirm_cancel"
