# Bot HTTP server

`server.py` exposes the judge contract from `challenge-testing-brief.md` §2. Composition and replies come from
`bot.compose` and `conversation_handlers.respond`, called through `flow_bridge.py` (a built-in fallback is used if
those modules are missing or raise).

## Run

    pip install -r requirements.txt
    uvicorn server:app --host 0.0.0.0 --port 8080      # one worker: state is in memory

| Endpoint | Behaviour |
|---|---|
| `GET /v1/healthz` | status, uptime, `contexts_loaded` per scope |
| `GET /v1/metadata` | identity; set `BOT_TEAM_NAME`, `BOT_TEAM_MEMBERS` (comma list), `BOT_CONTACT_EMAIL`, `BOT_MODEL`, `BOT_VERSION` env vars |
| `POST /v1/context` | stores by (scope, context_id); higher version replaces, same/lower version -> 409 `stale_version`; bad input -> 400 |
| `POST /v1/tick` | composes for listed triggers, highest urgency first; skips sent suppression keys, opted-out merchants, targets in a wait back-off, customer triggers without customer context; max 1 send per merchant/customer per tick, max 20 actions, 20 s budget |
| `POST /v1/reply` | `send` / `wait` / `end`; server guards: same inbound text 2x -> wait 24h, 3x -> end; opt-out ends and suppresses the merchant; never repeats a body |
| `POST /v1/teardown` | wipes all state |

## Tests

    python tests/test_context.py      # in-process against server:app
    python tests/test_tick.py
    python tests/test_reply.py
    BOT_URL=http://localhost:8080 python tests/test_reply.py   # same tests over HTTP (local or deployed)

The tests call `/v1/teardown` first, so never point them at the bot while a judge run is in progress.
Re-running `judge_simulator.py` warmup against a bot that already holds version 1 contexts shows FAIL (409, per spec):
restart the server or `curl -X POST $BOT_URL/v1/teardown` first.
