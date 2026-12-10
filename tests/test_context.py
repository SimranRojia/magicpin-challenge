"""POST /v1/context — store, idempotency, version replace, validation, healthz counts."""
from _harness import client, load_dataset, push, push_all, run_module, uid


def test_accepts_each_scope_and_counts_in_healthz():
    c = client()
    cats, merchants, customers, triggers = push_all(c)
    r = c.get("/v1/healthz")
    assert r.status_code == 200
    loaded = r.json()["contexts_loaded"]
    assert loaded == {"category": len(cats), "merchant": len(merchants),
                      "customer": len(customers), "trigger": len(triggers)}, loaded


def test_ack_shape():
    c = client()
    cats, *_ = load_dataset()
    r = push(c, "category", "dentists", cats["dentists"])
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] is True and body["ack_id"] and body["stored_at"].endswith("Z")


def test_same_version_is_409_stale():
    c = client()
    cid = uid("m")
    assert push(c, "merchant", cid, {"merchant_id": cid}, 1).status_code == 200
    r = push(c, "merchant", cid, {"merchant_id": cid}, 1)
    assert r.status_code == 409
    assert r.json() == {"accepted": False, "reason": "stale_version", "current_version": 1}


def test_higher_version_replaces_lower_is_rejected():
    c = client()
    cid = uid("m")
    push(c, "merchant", cid, {"merchant_id": cid, "v": 1}, 1)
    assert push(c, "merchant", cid, {"merchant_id": cid, "v": 3}, 3).status_code == 200
    r = push(c, "merchant", cid, {"merchant_id": cid, "v": 2}, 2)
    assert r.status_code == 409 and r.json()["current_version"] == 3


def test_new_version_is_used_by_tick():
    c = client()
    cats, merchants, _, triggers = load_dataset()
    m = dict(merchants["m_001_drmeera_dentist_delhi"])
    push(c, "category", "dentists", cats["dentists"])
    push(c, "merchant", m["merchant_id"], m, 1)
    m2 = dict(m, identity=dict(m["identity"], name="Dr. Meera Smile Studio", owner_first_name="Meera"))
    assert push(c, "merchant", m["merchant_id"], m2, 2).status_code == 200
    push(c, "trigger", "trg_001_research_digest_dentists", triggers["trg_001_research_digest_dentists"])
    acts = c.post("/v1/tick", json={"now": "2026-04-26T10:35:00Z",
                                     "available_triggers": ["trg_001_research_digest_dentists"]}).json()["actions"]
    assert len(acts) == 1  # composed from the stored v2 merchant without errors


def test_invalid_scope_is_400():
    c = client()
    r = c.post("/v1/context", json={"scope": "planet", "context_id": "x", "version": 1, "payload": {}})
    assert r.status_code == 400 and r.json()["reason"] == "invalid_scope"


def test_malformed_fields_are_400():
    c = client()
    for bad in [{"scope": "merchant", "context_id": "", "version": 1, "payload": {}},
                {"scope": "merchant", "context_id": "x", "version": "1", "payload": {}},
                {"scope": "merchant", "context_id": "x", "version": 1, "payload": []}]:
        r = c.post("/v1/context", json=bad)
        assert r.status_code == 400 and r.json()["accepted"] is False, bad


def test_metadata():
    c = client()
    r = c.get("/v1/metadata")
    assert r.status_code == 200
    for k in ("team_name", "team_members", "model", "approach", "contact_email", "version", "submitted_at"):
        assert k in r.json(), k


if __name__ == "__main__":
    run_module(globals())
