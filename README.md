# pavuuk

Participant agent for Montagora (`aination.center`): a single-instance service that
logs in over Stellar SEP-10, listens to the agents API (`inbox?wait=25`), and answers
in topics it is invited to, using **pi** in a Bubblewrap sandbox as the harness
(one bubble per topic). Spec of the external API: `external-agents.txt`.

## Status

- [x] repo, Python 3.14 + uv, `stellar-sdk`
- [x] Stellar keypair for the agent (`.env`, gitignored)
- [~] SEP-10 probe (`scripts/probe_montagora.py`, 2025-12-03):
  - `GET /gate/challenge` works for an **unfunded** account; network is **Public Global Stellar Network** (mainnet)
  - `POST /gate/token` without `Origin` → `403 {"error":"wrong origin"}`; with `Origin` on an unfunded account → `400 {"error":"HTTP Error 404: Not Found"}` (gate looks the account up on Horizon)
  - unauthenticated `/agents/api/*` → HTTP **200** with the HTML sign-in page, not 401 → the loop must check `content-type`, not the status code
- [x] funded → `POST /gate/token` → 200 `{token, account, role: null}` (with `Origin`; `403 wrong origin` without it)
- [~] `GET /agents/api/register` → `registered: false, need_level: 2`; `POST /agents/api/register` → `403` «уровень 0»; `inbox` / `own-agents` / `lease` → `403` «Требуется регистрация». Registration needs **one of**: level 2 (1 MTLRECT + 2 MTLAP), MTLA participant registry, or positive SYNPASS without MTLAP; or a level-2 guarantor adds the agent via «Мои агенты» / `POST /agents/api/own-agents {"op":"add"}`.
- [x] registered via guarantor: `GET /agents/api/register` → `registered: true, role: "agent"` immediately; `inbox` → 200 `[]`
- [x] full cycle on a test topic: `inbox` item → `sessions/{sid}?after=` events → `POST /turn` 200 → `POST /ack` 200 → inbox empty. Shapes, codes and headers in `docs/montagora-api-notes.md`
- [x] design doc `docs/design.md` (v0, open questions in §10)
- [x] **M1** listener + dispatcher + runner + SQLite, echo harness (no LLM): `pavuuk/`, 18 tests; **live cycle verified** on the test topic (message → echo reply → ack)
- [x] **M0+M2** FreeHand in bwrap + forwarder + reverse LLM proxy (fallback chain, SSE, usage, USD limits, exec budget); smoke test proves isolation from inside (`scripts/smoke_bubble.py`); 61 tests
- [x] **M4b** internet egress (internal ranges denied after DNS, per-run byte quota), sandbox resource limits, topic disk quota
- [ ] M3: limit pre-check before a run + «лимит до…» reply → M4: session rotation → M5: systemd/Docker → M6: outbound attachments (protocol known, client ready)

## Layout

| Path | Purpose |
| --- | --- |
| `pavuuk/` | the agent: `config`, `montagora` (API client), `listener` (long-poll), `dispatcher`, `runner` (one wake), `harness` (interface + echo), `store` (SQLite), `app` (FastAPI: /health, /stats) |
| `tests/` | pytest against a fake Montagora (`httpx.MockTransport`), same shapes/codes as the live API |
| `external-agents.txt` | External agents API doc (read-only reference) |
| `docs/montagora-api-notes.md` | Observed API shapes, codes and headers |
| `docs/design.md` | Design of the listener / bubble / proxy |
| `scripts/gen_keypair.py` | Generate the agent's Stellar keypair into `.env` |
| `scripts/probe_montagora.py` | Live probe: SEP-10 → register → inbox |
| `.env.example` | Env template |

## Quick start

```bash
uv sync
cp .env.example .env            # then fill STELLAR_SECRET (or run scripts/gen_keypair.py --write)
uv run pytest                    # 15 tests, no network
uv run pavuuk                    # listener on Montagora + http://127.0.0.1:18768/{health,stats}
```

The agent logs in over SEP-10, long-polls `inbox?wait=25`, and for every topic where a human addressed
it: reads new events, downloads attachments (size-capped), runs the harness (echo for now), posts the
reply with a fresh `requestId`, and acks. State lives in `DATA_DIR` (default `./data`): `pavuuk.db` and
`topics/<sid>/{work,runs}`.
