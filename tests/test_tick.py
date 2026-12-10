"""POST /v1/tick — proactive sends: action schema, dedupe, opt-out suppression, restraint."""
from _harness import client, load_dataset, push, push_all, run_module

NOW = "2026-04-26T10:35:00Z"
REQUIRED = ("conversation_id", "merchant_id", "customer_id", "send_as", "trigger_id", "template_name",
            "template_params", "body", "cta", "suppression_key", "rationale")


def tick(c, ids, now=NOW):
    r = c.post("/v1/tick", json={"now": now, "available_triggers": ids})
    assert r.status_code == 200, r.json()
    return r.json()["actions"]


def test_empty_tick_returns_empty_actions():
    c = client()
    assert tick(c, []) == []
    assert tick(c, ["trg_does_not_exist"]) == []


def test_merchant_trigger_action_schema():
    c = client()
    push_all(c)
    acts = tick(c, ["trg_001_research_digest_dentists"])
    assert len(acts) == 1
    a = acts[0]
    for k in REQUIRED:
        assert k in a, k
    assert a["merchant_id"] == "m_001_drmeera_dentist_delhi"
    assert a["send_as"] == "vera" and a["customer_id"] is None
    assert a["body"].strip() and isinstance(a["template_params"], list)
    print("    body:", a["body"][:160])


def test_customer_trigger_sends_on_behalf():
    c = client()
    push_all(c)
    acts = tick(c, ["trg_003_recall_due_priya"])
    assert len(acts) == 1
    a = acts[0]
    assert a["customer_id"] == "c_001_priya_for_m001"
    assert a["send_as"] == "merchant_on_behalf"
    print("    body:", a["body"][:160])


def test_customer_trigger_waits_for_customer_context():
    c = client()
    cats, merchants, _, triggers = load_dataset()
    push(c, "category", "dentists", cats["dentists"])
    push(c, "merchant", "m_001_drmeera_dentist_delhi", merchants["m_001_drmeera_dentist_delhi"])
    push(c, "trigger", "trg_003_recall_due_priya", triggers["trg_003_recall_due_priya"])
    assert tick(c, ["trg_003_recall_due_priya"]) == []


def test_same_trigger_not_sent_twice():
    c = client()
    push_all(c)
    assert len(tick(c, ["trg_001_research_digest_dentists"])) == 1
    assert tick(c, ["trg_001_research_digest_dentists"], "2026-04-26T10:40:00Z") == []


def test_all_seed_triggers_unique_conversations_and_cap():
    c = client()
    _, _, _, triggers = push_all(c)
    acts = tick(c, list(triggers))
    assert 0 < len(acts) <= 20
    convs = [a["conversation_id"] for a in acts]
    assert len(set(convs)) == len(convs)
    targets = [a["customer_id"] or a["merchant_id"] for a in acts]
    assert len(set(targets)) == len(targets), "at most one send per merchant/customer per tick"
    for a in acts:
        for k in REQUIRED:
            assert k in a, (k, a["trigger_id"])
        assert a["body"].strip(), a["trigger_id"]
    print(f"    {len(acts)} actions for {len(triggers)} triggers")


def test_opted_out_merchant_gets_no_more_ticks():
    c = client()
    push_all(c)
    a = tick(c, ["trg_001_research_digest_dentists"])[0]
    r = c.post("/v1/reply", json={"conversation_id": a["conversation_id"], "merchant_id": a["merchant_id"],
                                  "customer_id": None, "from_role": "merchant",
                                  "message": "Not interested. Stop messaging me.",
                                  "received_at": "2026-04-26T10:42:00Z", "turn_number": 2})
    assert r.json()["action"] == "end"
    assert tick(c, ["trg_002_compliance_dci_radiograph"], "2026-04-26T10:45:00Z") == []


def test_malformed_tick_is_400_with_empty_actions():
    c = client()
    r = c.post("/v1/tick", json={"now": NOW, "available_triggers": "trg_001"})
    assert r.status_code == 400 and r.json()["actions"] == []


if __name__ == "__main__":
    run_module(globals())
