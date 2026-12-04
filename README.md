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
- [x] `docs/architecture.md` (living map), `docs/backlog.md`, `docs/adr/`, `docs/plans/`
- [x] **M1** listener + dispatcher + runner + SQLite, echo harness (no LLM): `pavuuk/`, 18 tests; **live cycle verified** on the test topic (message → echo reply → ack)
- [x] **M0+M2** FreeHand in bwrap + forwarder + reverse LLM proxy (fallback chain, SSE, usage, USD limits, exec budget); smoke test proves isolation from inside (`scripts/smoke_bubble.py`); 61 tests
- [x] **M4b** internet egress (internal ranges denied after DNS, per-run byte quota), sandbox resource limits, topic disk quota
- [x] **M5** Docker image + CI (tests → ghcr.io), compose with the minimal security options, runbook
- [ ] M3: limit pre-check before a run + «лимит до…» reply → M4: session rotation → M6: outbound attachments → M7 user notes → M8 summary

## Layout

| Path | Purpose |
| --- | --- |
| `pavuuk/` | the agent: `config`, `montagora` (API client), `listener` (long-poll), `dispatcher`, `runner` (one wake), `harness` (interface + echo), `store` (SQLite), `app` (FastAPI: /health, /stats) |
| `tests/` | pytest against a fake Montagora (`httpx.MockTransport`), same shapes/codes as the live API |
| `external-agents.txt` | External agents API doc (read-only reference) |
| `docs/montagora-api-notes.md` | Observed API shapes, codes and headers |
| `AI_FIRST.md`, `AGENTS.md` | Repo contract and agent rules (hard bans, change procedure) |
| `docs/architecture.md` | Living map: components, flows, storage, security, config |
| `docs/backlog.md`, `docs/plans/`, `docs/adr/` | Open questions, plans with acceptance criteria, decisions |
| `justfile` | Operational commands (`just`, `just test`, `just smoke`, …) |
| `scripts/gen_keypair.py` | Generate the agent's Stellar keypair into `.env` |
| `scripts/probe_montagora.py` | Live probe: SEP-10 → register → inbox |
| `scripts/mock_upstream.py`, `scripts/smoke_bubble.py` | OpenAI-compatible mock router; end-to-end bubble smoke + isolation proof |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | Image → `ghcr.io/montelibero/pavuuk`, tests + build in CI |
| `docs/runbooks/production.md` | Production: prerequisites, deploy, .env, operations, troubleshooting |
| `.env.example` | Env template |

## Quick start (dev)

```bash
uv sync
cp .env.example .env            # then fill STELLAR_SECRET and LLM_* (or run scripts/gen_keypair.py --write)
uv run pytest                    # 61 tests, no network
uv run pavuuk                    # listener on Montagora + http://127.0.0.1:18768/{health,stats}
uv run python scripts/smoke_bubble.py   # FreeHand in bwrap -> proxy -> egress -> mock: isolation proof
```

## Production (Docker)

CI builds `ghcr.io/montelibero/pavuuk:latest` on every push to `main` (tests first). See `docs/runbooks/production.md`:

```bash
curl -O https://raw.githubusercontent.com/Montelibero/pavuuk/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/Montelibero/pavuuk/main/.env.example   # fill, chmod 600
docker compose pull && docker compose up -d
curl -s 127.0.0.1:18768/health
```

The container runs as uid 1000 with `seccomp/apparmor/systempaths=unconfined` only (no `--privileged`): that
is the minimal set that lets bubblewrap build the sandbox inside Docker. `/health` and `/stats` are published
on the host's localhost; state lives in `./data`.

The agent logs in over SEP-10, long-polls `inbox?wait=25`, and for every topic where a human addressed
it: reads new events, downloads attachments (size-capped), runs the harness (FreeHand in a sandbox with the
last 10 messages + everything addressed to it, full history on disk for grep), posts the reply with a fresh
`requestId`, and acks. The LLM key never enters the sandbox: the sandbox talks to a reverse proxy that holds it,
with per-user USD limits and a per-run budget; internet egress goes through a second proxy that denies all
internal ranges.
