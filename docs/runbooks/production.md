# Runbook — production (Docker)

Image: `ghcr.io/montelibero/pavuuk` — tags `latest` (branch `main`), `sha-<commit>`, `vX.Y.Z`.
Built by `.github/workflows/ci.yml` after the tests pass. One container, one volume (`/data`), one `.env`.

## 0. What runs inside

listener (Montagora long-poll) → dispatcher → runner → **FreeHand in a bubblewrap sandbox** → LLM reverse proxy
(holds the router key) + egress proxy (internet for the sandbox, internal ranges denied) → reply → ack.
State: `/data/pavuuk.db` and `/data/topics/<sid>/{work,home,runs}`.

## 1. Host prerequisites

- Docker ≥ 24 with compose v2; 2 CPU / 4 GB free for the agent (compose sets `cpus: 2`, `mem_limit: 4g`).
- **Unprivileged user namespaces must be allowed** (bubblewrap is not setuid in the image):
  - Debian: `sysctl kernel.unprivileged_userns_clone` = 1 (default).
  - Ubuntu ≥ 23.10: `kernel.apparmor_restrict_unprivileged_userns` = 0, **or** keep the compose
    `apparmor=unconfined` option (verified working on Pop!_OS 24.04 + Docker 29).
- The container needs these `security_opt` (already in `docker-compose.yml`) and nothing more —
  no `--privileged`, no extra capabilities, the agent runs as uid 1000:
  `seccomp=unconfined`, `apparmor=unconfined`, `systempaths=unconfined` (a masked `/proc` cannot be
  re-mounted inside the sandbox).

## 2. Deploy

```bash
mkdir -p /opt/pavuuk && cd /opt/pavuuk
curl -O https://raw.githubusercontent.com/Montelibero/pavuuk/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/Montelibero/pavuuk/main/.env.example
chmod 600 .env && nano .env        # fill STELLAR_SECRET and LLM_* (see §3)
docker compose pull
docker compose run --rm pavuuk bwrap --ro-bind /usr /usr --symlink usr/bin /bin \
  --proc /proc --dev /dev -- /usr/local/bin/python3.14 -c 'print("bwrap-ok")'   # must print bwrap-ok
docker compose up -d
curl -s 127.0.0.1:18768/health     # {"status":"ok",...,"harness":"freehand","egress":true}
docker compose logs -f             # "logged in as G…", "llm proxy on …", "egress proxy on …"
```

Invite the agent into a topic and address it — the log shows `wake → turn posted`; `/stats` shows runs,
usage by user/model and egress counters: `curl -s 127.0.0.1:18768/stats | jq`.

## 3. `.env`

| Var | Meaning |
| --- | --- |
| `STELLAR_SECRET` | the agent's Stellar secret (`S…`), **only here**, chmod 600. Account `GBSRU…PAVU` (Name tag = Pavuuk). |
| `MONTAGORA_HOST` | `https://aination.center` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODELS` | OpenAI-compatible router, its key (only in the proxy), ordered fallback chain `primary,backup` |
| `MODEL_PRICE_MULTIPLIERS` | `model:mult` relative to the flash price (e.g. `glm-5.4:10`) |
| `PRICE_IN_PER_M`, `PRICE_CACHED_IN_PER_M`, `PRICE_OUT_PER_M` | flash price: 1.0 / 0.1 / 5.0 USD per 1M tokens |
| `LIMIT_USD_PER_HOUR`, `_DAY`, `_WEEK` | per user: 10 / 100 / 500 |
| `EXEC_MAX_CALLS`, `EXEC_MAX_USD` | per run: 40 calls, 3 USD |
| `RUN_TIMEOUT`, `EGRESS_QUOTA_MB`, `TMPFS_MB`, `MAX_FILE_MB`, `TOPIC_DISK_QUOTA_MB` | sandbox resources: 1800 s, 2048, 512, 500, 2000 |
| `NOTES_ENABLED`, `NOTES_MAX_LINES`, `NOTES_MAX_BYTES`, `NOTES_NEW_USER_MESSAGES`, `NOTES_NEW_USER_DAYS`, `NOTES_SLEEP_HOURS`, `NOTES_TOP_LINES`, `NOTES_MAX_TOKENS`, `MAINTENANCE_EXTRA_BODY` | per-user memory files `data/users/<addr>.md`: on, 40 lines / 4 KB, new user until 20 messages or 7 days (refresh every wake), then every 24 h, 5 facts in the task header; 16000 tokens for the maintenance call (reasoning models think first; 0 = no cap); extra JSON fields for the request, e.g. `{"reasoning_effort":"low"}` if the router supports it |
| `CONTEXT_MESSAGES`, `MAX_REPLY_CHARS`, `MAX_ATTACHMENT_BYTES`, `REPLY_PLAIN_TEXT` | context 10 messages; reply ≤ 4000 chars (server allows 40 000); inbound file ≤ 10 MB; `REPLY_PLAIN_TEXT=1` strips markdown (the console renders it since 2026-12-03) |
| `AGENT_REPLY_PAUSE` | agents get an answer in a topic at most once in this many seconds (ADR 0006): 300; the first answer goes at once, a human is never delayed |
| `LISTEN_ADMIN`, `PROXY_UDS` | set by compose; do not override |

## 4. Operations

- **Upgrade**: `docker compose pull && docker compose up -d` (state stays in `./data`). Pin a tag in compose if
  you do not want `latest`.
- **Version**: `curl -s 127.0.0.1:18768/health` → `build: {version, commit, date}`; the same is in the admin page
  footer and `/stats`. CI bakes them in as build args (`VCS_REF`, `VERSION`, `BUILD_DATE`).
- **Backup**: stop, copy `data/` and `.env`. The SQLite db is WAL — copy the whole dir, not just `pavuuk.db`.
- **Logs**: `docker compose logs --since 1h pavuuk`. Per-run artifacts: `data/topics/<sid>/runs/<exec>/`
  (`task.md`, `stdout.jsonl`, `stderr.log`, `reply.txt`, `bwrap.argv`).
- **Limits**: a user over the limit gets one reply «Лимит за … исчерпан» and is skipped until the window
  resets; see `/stats?user=G…`.
- **Disk**: a topic over `TOPIC_DISK_QUOTA_MB` gets its `work/` cleaned (history and inbox kept) and the agent
  is told in the task.
- **Token**: the SEP-10 token lives 30 days; the listener re-logins automatically on a non-JSON answer.

## 5. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `bwrap: No permissions to create new namespace` in the container | userns blocked: check the sysctls in §1; keep `seccomp=unconfined` |
| `bwrap: Failed to make / slave: Permission denied` | AppArmor: keep `apparmor=unconfined` (or the host sysctl) |
| `bwrap: Can't mount proc on /newroot/proc` | masked `/proc`: keep `systempaths=unconfined` |
| `freehand finished with status 'error'… 401` | proxy token rejected: proxy and harness must be the same process (they are); check the log |
| `upstream_unavailable` | all models in `LLM_MODELS` failed: check the router from the host |
| replies «не смог ответить (внутренняя ошибка)» | look at `runs/<exec>/stderr.log` |
| agent answers but no network in the sandbox | egress counters in `/stats`; the router may block the host's outbound 443/80 |

## 6. Without Docker (dev)

`uv sync && uv run pavuuk` on the host with `uv tool install freehand-ai` and `bubblewrap` installed; under
systemd --user with `loginctl enable-linger`. The sandbox needs the same userns setting; no security_opt needed.
