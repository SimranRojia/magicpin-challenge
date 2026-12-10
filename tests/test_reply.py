"""POST /v1/reply — engaged, auto-reply, intent transition, opt-out, curveball, no repeats."""
from _harness import client, push_all, run_module

NOW = "2026-04-26T10:35:00Z"
MID = "m_001_drmeera_dentist_delhi"
AUTO = "Thank you for contacting Dr. Meera's Dental Clinic! Our team will respond shortly."


def start(c, trigger="trg_001_research_digest_dentists"):
    push_all(c)
    acts = c.post("/v1/tick", json={"now": NOW, "available_triggers": [trigger]}).json()["actions"]
    assert acts, "tick produced no action to reply to"
    return acts[0]["conversation_id"]


def reply(c, conv, msg, turn, mid=MID):
    r = c.post("/v1/reply", json={"conversation_id": conv, "merchant_id": mid, "customer_id": None,
                                  "from_role": "merchant", "message": msg,
                                  "received_at": "2026-04-26T10:42:00Z", "turn_number": turn})
    assert r.status_code == 200, r.json()
    out = r.json()
    assert out["action"] in ("send", "wait", "end") and out.get("rationale"), out
    if out["action"] == "send":
        assert out["body"].strip() and out.get("cta"), out
    if out["action"] == "wait":
        assert isinstance(out["wait_seconds"], int) and out["wait_seconds"] > 0, out
    return out


def test_engaged_reply_sends():
    c = client()
    conv = start(c)
    out = reply(c, conv, "Yes please send the abstract. Also draft the patient WhatsApp.", 2)
    assert out["action"] == "send"
    print("    body:", out["body"][:160])


def test_intent_transition_goes_to_action():
    c = client()
    conv = start(c)
    out = reply(c, conv, "Ok lets do it. Whats next?", 2)
    assert out["action"] == "send"
    low = out["body"].lower()
    assert not any(q in low for q in ["would you", "do you", "can you tell", "what if", "how about"]), out["body"]
    print("    body:", out["body"][:160])


def test_auto_reply_same_conversation_backs_off_then_ends():
    c = client()
    conv = start(c)
    actions = [reply(c, conv, AUTO, t)["action"] for t in (2, 3, 4, 5)]
    print("    actions:", actions)
    assert actions[1] in ("wait", "end") and "end" in actions[:3]
    assert actions[-1] == "end"


def test_auto_reply_across_conversations_like_simulator():
    """judge_simulator.py sends the canned text on a new conversation_id each turn."""
    c = client()
    push_all(c)
    msg = "Thank you for contacting us! Our team will respond shortly."
    actions = [reply(c, f"conv_auto_{i}", msg, i + 1)["action"] for i in range(1, 5)]
    print("    actions:", actions)
    assert "end" in actions[:3]


def test_hostile_ends_and_stays_ended():
    c = client()
    conv = start(c)
    assert reply(c, conv, "Stop messaging me. This is useless spam.", 2)["action"] == "end"
    assert reply(c, conv, "hello?", 3)["action"] == "end"


def test_off_topic_stays_on_mission():
    c = client()
    conv = start(c)
    out = reply(c, conv, "Btw can you also help me with my GST filing this month?", 2)
    assert out["action"] in ("send", "wait")
    if out["action"] == "send":
        print("    body:", out["body"][:160])


def test_unknown_conversation_is_handled():
    c = client()
    push_all(c)
    reply(c, "conv_never_started", "Hi, what is this about?", 1)


def test_never_repeats_a_body_in_a_conversation():
    c = client()
    conv = start(c)
    bodies = []
    for t, msg in enumerate(["Hmm ok", "Tell me more", "Hmm ok", "Tell me more"], start=2):
        out = reply(c, conv, msg, t)
        if out["action"] == "send":
            bodies.append(out["body"])
        if out["action"] == "end":
            break
    assert len(bodies) == len(set(bodies)), bodies


def test_short_repeated_replies_are_not_auto_replies():
    c = client()
    push_all(c)
    for i, msg in enumerate(["Confirm", "CONFIRM", "confirm"], start=1):
        out = reply(c, f"conv_short_{i}", msg, 2)
        assert out["action"] == "send", (msg, out)


if __name__ == "__main__":
    run_module(globals())
