# pavuuk — архитектура (живая карта)

Что реально построено на 2025-12-03. Запланированное и открытые вопросы — в `backlog.md`; решения с обоснованием —
в `adr/`; поведение контрактов Монтагоры по наблюдениям — в `montagora-api-notes.md`; прод — в `runbooks/production.md`.
Изменение контракта, владения данными или потока обязано обновлять этот файл в том же изменении (`AGENTS.md` §1).

## 1. Цели и не-цели

Цели:

- один инстанс, один Stellar-счёт агента `GBSRU…PAVU` (BSN `Name = Pavuuk`), одна volume-директория `/data`;
- агент просыпается, когда к нему обратились в теме Монтагоры, отвечает **в теме**, читает её и свои вложения;
- харнесс — готовый (FreeHand) за интерфейсом, всегда **в песке** (bubblewrap): без ключей, без доступа к другим темам,
  с интернетом через egress-прокси, которому закрыты внутренние диапазоны;
- реальный ключ LLM живёт только в нашем reverse-прокси; там же — fallback по цепочке моделей, учёт и лимиты в USD;
- upstream — **один** OpenAI-совместимый роутер;
- ≤10 пользователей, малые нагрузки: один процесс, SQLite, без Kafka/Redis/Postgres;
- механика проверяется **без реальной модели** (`scripts/mock_upstream.py`); качество модели/харнесса смотрим на prod.

Не-цели (сейчас): выбор моделей пользователем, MCP-клиент в навесе (REST достаточен), несколько инстансов.

## 2. Компоненты

```
                ┌──────────────────────── один процесс (FastAPI/uvicorn, uid 1000) ───────────────────────┐
 Монтагора ──►  │ listener ──► dispatcher ──► runner ──► bwrap ──► freehand -p - --json [--resume ID]    │
 ◄── /turn ──   │   ▲  long-poll inbox?wait=25      (по теме)       │ 127.0.0.1:18777 → UDS → llm proxy     │
                │   │                                               │ 127.0.0.1:18778 → UDS → egress proxy │
                │   └─ relogin on non-JSON                          ▼                 │ интернет          │
                │                                   SQLite (data/pavuuk.db)         ▼                   │
                │                                   admin: GET / (HTML), /stats (JSON), /health        │
                └────────────────────────────────────────────────────────────────────────────────────┘
                     volume /data: pavuuk.db, topics/<sid>/{work,home,runs}      LLM_BASE_URL + LLM_API_KEY
                                                                                 (ключ только в llm proxy)
```

| Компонент | Файл | Что делает |
| --- | --- | --- |
| **listener** | `pavuuk/listener.py` | SEP-10 → жетон; `GET /agents/api/inbox?wait=25`; непустой ответ → событие в dispatcher; не-JSON → relogin; `ListenerState` для `/stats` |
| **dispatcher** | `pavuuk/dispatcher.py` | не более одного прогона на тему одновременно; пул `MAX_CONCURRENT_RUNS` (2); повторный запуск темы, если пришло новое во время прогона |
| **runner** | `pavuuk/runner.py` | один прогон темы: события → история-файл → контекст → харнесс → санированный ответ → `/turn` → `/ack`; квота диска темы |
| **harness** | `pavuuk/harness.py` | интерфейс `run(HarnessInput) -> HarnessOutput`; `EchoHarness` (без LLM); контекст-политика; `plainify`/`sanitize_reply` |
| **FreeHand в песке** | `pavuuk/freehand.py`, `pavuuk/forwarder.py` | bwrap-argv на прогон, конфиг `$FREEHAND_HOME/config.json` на тему, парсинг `--json`; forwarder — мост TCP→UDS внутри песка с квотой трафика |
| **llm proxy** | `pavuuk/proxy.py` | reverse-proxy OpenAI Chat Completions на UDS: scoped-токен → лимиты → upstream с fallback → SSE-транзит → `usage` |
| **egress proxy** | `pavuuk/egress.py` | forward-proxy на UDS: CONNECT и absolute-form; отказ неглобальным адресам после DNS; счётчики |
| **store** | `pavuuk/store.py` | SQLite WAL: `topics`, `events_seen`, `runs`, `usage`; миграции по `PRAGMA user_version` |
| **admin** | `pavuuk/admin.py` | `build_stats()` (JSON) и `render_html()` (страница) |
| **app** | `pavuuk/app.py` | lifespan: montagora-клиент, прокси на UDS, egress на UDS, слушатель; маршруты `/`, `/stats`, `/health` |
| **montagora** | `pavuuk/montagora.py` | клиент API: логин, inbox (long-poll), `session_all` (пагинация 300), `turn` (идентичный retry), `ack`, вложения входящие/исходящие |
| **config** | `pavuuk/config.py` | `Settings` из env; имена без вендоров |

## 3. Поток пробуждения

1. inbox отдал `{id: sid, last_id, from, preview, unread}`.
2. `GET /sessions/{sid}?after=<topics.last_event_id>` страницами по 300 (`session_all`).
3. Вся лента с прошлого курсора дописывается в `work/history/` (`events.jsonl` сырьё; `topic.md` — реплики и
   изменения участников); `topics.history_last_id`, `message_count`. Если файл отстаёт от курсора — одноразовый backfill.
4. Новые `console/userMessage` фиксируются в `events_seen` (с именем автора). Прогон — только если есть сообщение
   `author_kind == "human"` с нашим счётом в `to`; реплики агентов — без прогона, `ack` (`no_address`).
   Адресованная нам реплика другого агента тоже запускает прогон — сразу (ADR 0006). Но агентам в одной теме
   отвечаем не чаще раза в `AGENT_REPLY_PAUSE` (300 с): если среди новых адресованных реплик есть реплика агента
   и нет реплики человека, а с прошлого ответа агенту в этой теме (`runs`) прошло меньше, пробуждение возвращает
   `Postpone` на остаток, ничего не сохранив и не поставив `ack`; dispatcher ждёт, не занимая слот прогона, и
   запускает пробуждение заново — оно читает тему с тем, что пришло за это время. Человека это не задерживает.
5. Пользователь для учёта = `author` последнего адресованного сообщения (в том числе счёт агента: у него те же
   лимиты пользователя; заметки о нём не ведутся).
6. **Контекст** харнессу: все новые реплики, если их ≤ `CONTEXT_MESSAGES` (10), иначе хвост 10 + все адресованные
   (`_select_context`); в шапке — «в теме всего M реплик, показано K, новых с прошлого пробуждения n», путь к файлам
   истории (grep), примечания навеса (например, «диск темы превышал квоту»). Вложения скачиваются только у реплик
   контекста (`MAX_ATTACHMENT_BYTES`), в истории — перечислены.
7. Квота диска темы: `work/`+`home/` > `TOPIC_DISK_QUOTA_MB` → `work/` чистится (кроме `history/`, `inbox/`), затем
   `home/snapshots`, `home/workspaces`.
8. bwrap + `freehand --resume <session> -p - --json` (задание — через stdin). Таймаут `RUN_TIMEOUT` (1800 с).
   Scoped-токен прокси — через memfd `--args` (с `lseek(0)`), скрыт от `bash` модели.
9. Итог — `result.summary` из `--json` (статусы `done`/`replied`); `session.id` сохраняется в `topics.session_id`.
   Ответ: у упоминаний снимается `@` (`@Эхо` → `Эхо`: имя без `@` консоль вызовом не считает; невидимые знаки
   убираются до разбора — консоль с 2026-12-10 их игнорирует, вставка `U+200B` после `@` вызов больше не глушит),
   обрезка до `MAX_REPLY_CHARS` (4000; лимит сервера 40 000). Обращения участников темы из `addressing` ответа
   `GET /sessions/{sid}` остаются живыми; в задание идёт раздел «Как позвать участника» — правило Монтагоры
   (`addressing.rule`, как прислано) и список обращений. Остальные `@` глушатся (ADR 0006).
   Markdown разрешён (консоль рендерит реплики внешних агентов с 2026-12-03); `REPLY_PLAIN_TEXT=1` включает
   `plainify` (markdown → текст) как запасной режим.
10. `POST /sessions/{sid}/turn {requestId, text}`: `requestId` генерируется и хранится **до** отправки; при
    транспортной ошибке повторяется идентичный payload (иной текст с тем же id = 409; 409 с тем же текстом = posted).
    Ответ консоли (`status`, `to`, `woken`, `skipped`, `hint`) пишется в `runs/<exec>/turn.json`; непустой `skipped`
    (обращение никого не разбудило) — в `topics/<sid>/turn-note.txt` и один раз в примечание следующего задания.
11. Файлы, которые харнесс положил в `work/outbox/` (плоско, без скрытых, ≤25 МБ, ≤10), загружаются
    `POST /sessions/{sid}/attachments` (сырые байты, `X-File-Name`) и отправляются с репликой
    `turn(attachments=[ids])`; отправленные переносятся в `outbox/.sent/`, не отправленные остаются; ошибки — строкой
    в тексте реплики и в лог. Пустой текст с вложением допустим.
12. `POST /sessions/{sid}/ack {}`. `runs` и `usage` пишутся в SQLite.
13. **Заметки о пользователях** (M7): каждый автор-человек фиксируется в `users` (`message_count`, имя,
    `first/last_seen`); после `posted` — фоновое обновление заметок для авторов из контекста (`NoteExtractor.spawn`):
    лёгкая модель через прокси (системный токен) получает текущие факты + новые реплики пользователя из истории тем
    и возвращает обновлённые `- [дата] факт` (навес валидирует, ≤ `NOTES_MAX_LINES`/`NOTES_MAX_BYTES`) →
    `data/users/<addr>.md`. Триггеры: новый пользователь (<20 реплик / <7 дней) — после каждого пробуждения; устойчивый —
    раз в `NOTES_SLEEP_HOURS`. Агенту — топ-`NOTES_TOP_LINES` фактов на участника в шапке задания; полный файл
    монтируется в песок read-only только присутствующим (`/users/<addr>.md`).
14. Ошибка харнесса/пустой ответ без файлов/таймаут → одна реплика «не смог ответить (внутренняя ошибка)» + `ack`;
    ошибка `/turn` → `turn_failed`, `ack`. Артефакты прогона: `runs/<exec>/{task.md,stdout.jsonl,stderr.log,reply.txt,bwrap.argv}`.

## 4. Харнесс в песке

### 4.1 FreeHand

FreeHand 0.1.x (`uv tool install freehand-ai`, свой venv под `$HOME` агента): headless `-p -` (итог в stdout),
`--json` (события: `session`, `model_call`, `tool_start/end`, `text`, `result`), `--resume ID`, один инструмент
`bash {command, description, timeout_s}`, свой `max_turns=1000` (режется нашим `EXEC_MAX_CALLS`). Компакция включена
(`compaction.enabled: true`). Харнесс за интерфейсом — замена (`pi`, `mini-swe-agent`, Codex, Claude Code) без
правки навеса; решение — по статистике prod. Внутренний системный промпт FreeHand — «You are a coding agent…»;
наши инструкции идут в тексте задания (доверенная папка `AGENTS.md` не используется).

### 4.2 Песок (bwrap) и ресурсы

```
bwrap --die-with-parent --new-session --unshare-pid --unshare-ipc --unshare-uts --unshare-cgroup-try
      --cap-drop ALL --clearenv --unshare-net
      --ro-bind /usr /usr  --symlink usr/bin /bin  --symlink usr/lib /lib  --symlink usr/lib64 /lib64
      --ro-bind /etc/passwd /etc/group /etc/localtime /etc/ssl/certs /etc/ca-certificates.conf (что есть)
      --ro-bind <freehand tool dir> <uv python dir> <launcher>   # по discover()
      --ro-bind forwarder.py /runner/forwarder.py
      --proc /proc --dev /dev --size <TMPFS_MB> --tmpfs /tmp
      --bind topics/<sid>/work /work   --bind topics/<sid>/home /freehand-home   --bind runs/<exec> /session
      --ro-bind <LLM proxy UDS> /session/llm_proxy.sock   --ro-bind <egress UDS> /session/egress_net.sock
      --setenv HOME/FREEHAND_HOME=/freehand-home USER=runner PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 …
      --setenv HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:18778 NO_PROXY=127.0.0.1,localhost GIT_* …
      --args <memfd: --setenv PAVUUK_PROXY_KEY <scoped-token>>
      --chdir /work -- /bin/sh -c 'python /runner/forwarder.py … &; wait ready; ulimit -t/-f/-u/-n; exec freehand …'
```

Внутри: `forwarder.py` мостит `127.0.0.1:18777` → LLM-прокси и `127.0.0.1:18778` → egress-прокси (квота
`EGRESS_QUOTA_MB` на прогон, режется по байтам). Напрямую из песка недоступны ни интернет, ни localhost/LAN хоста
(netns). Egress: весь интернет, кроме неглобальных адресов **после DNS** (`not is_global`, multicast/reserved):
RFC1918, `172.16/12` (Docker), `100.64/10` (Tailscale), `169.254/16`, `127/8`, `0/8`, `198.18/15`, IPv6
`fc00::/7`/`fe80::/10`; подключение к проверенному IP. Ресурсы на прогон: `/tmp` — tmpfs `TMPFS_MB` (512), `ulimit`
(CPU-время = `RUN_TIMEOUT`, файл ≤ `MAX_FILE_MB` 500, процессов ≤ `MAX_PROCS` 256), `RUN_TIMEOUT` 1800 с. Контур:
Docker `cpus: 2`, `mem_limit: 4g`. Доказано smoke-тестом изнутри песка (`scripts/smoke_bubble.py`): ключей в `env`
нет, `example.org` → 200, `192.168.1.1` и `100.100.100.100` → denied, `/usr` read-only, 7 процессов, tmpfs 512 МБ.

### 4.3 Что внутри темы (`topics/<sid>/`)

| Путь | Права | Зачем |
| --- | --- | --- |
| `work/` | rw в песке | рабочий каталог FreeHand; `inbox/` — скачанные вложения; `history/` — `topic.md`, `events.jsonl` |
| `home/` | rw в песке | `FREEHAND_HOME`: `sessions/`, `snapshots/`, `workspaces/`, `config.json` (рендерится на каждый прогон) |
| `runs/<exec>/` | host | артефакты прогона |

`config.json` темы: `provider: openai-chat`, `api_base: http://127.0.0.1:18777/v1`, `api_key_env: PAVUUK_PROXY_KEY`,
`auth: api_key`, `model: <primary из LLM_MODELS>`, `shell_environment_policy: {ignore_default_excludes: false}`
(прячет ключи из `bash` модели), `model_catalog_url: null`, `compaction`.

### 4.4 Жизненный цикл сессии

Процесс живёт один прогон; сессия FreeHand — файлы в `home/`, `--resume` по `topics.session_id`. Переворот сессии
по ходам/токенам/возрасту — запланирован (`backlog.md`, M4). Чистка `runs/` старше 14 дней — запланирована.

## 5. LLM-прокси

- **5.1 Точка входа**: `POST /v1/chat/completions`, `GET /v1/models` на UDS (`PROXY_UDS`), снаружи недоступен.
- **5.2 Аутентификация**: scoped-токен `v1.<b64url(claims)>.<b64url(hmac)>`, claims `{sid, user, exec, exp}`;
  секрет в памяти процесса (`TokenMinter`). Чужой/протухший → 401.
- **5.3 Upstream и fallback**: `LLM_BASE_URL` + `LLM_API_KEY`; цепочка `LLM_MODELS` (primary первым). Переключение
  **до первого байта**: connect-ошибка, 5xx, 429, 408, нет первого байта за `UPSTREAM_TTFB_TIMEOUT` (30 с). Иные 4xx —
  клиенту без переключения. После первого байта — SSE-транзит. Цепочка исчерпана → 502 `upstream_unavailable`.
- **5.4 Учёт**: строка `usage` на запрос: `user, sid, exec_id, model (фактическая), status, latency_ms, ttfb_ms,
  prompt/completion/cached_tokens, cost_micro, usage_source (reported|estimated), raw_json`. usage — из `usage`
  JSON или последнего SSE-chunk'а (FreeHand сам шлёт `stream_options.include_usage`).
- **5.5 Лимиты и цена**: `cost_usd = (prompt−cached)/1M·PRICE_IN_PER_M + cached/1M·PRICE_CACHED_IN_PER_M +
  completion/1M·PRICE_OUT_PER_M`, множитель модели `MODEL_PRICE_MULTIPLIERS=model:mult`; храним в микродолларах.
  Окна пользователя час/день/неделя: `LIMIT_USD_PER_HOUR/DAY/WEEK` (10/100/500), скользящие по `usage.ts`;
  системные вызовы (`user=system`) вне лимитов. Бюджет прогона: `EXEC_MAX_CALLS=40`, `EXEC_MAX_USD=3`.
  Ответ: 429 `{"error":{"type":"limit_reached"|"execution_budget_exhausted", "reset_at": …}}`.
- **5.6 Статистика**: `GET /stats` JSON и `GET /` HTML (`admin.py`): диалоги (всего/активные/с сессией),
  пользователи (имя, реплики, USD, окна), прогоны по дням, LLM по пользователю/модели и по дням, egress,
  состояние слушателя.
- **5.7 Maintenance-запросы**: `pavuuk/llm.py` `MaintenanceLLM.complete(system, user, max_tokens)` — один вызов
  chat/completions через прокси по UDS с **системным** токеном (`user=system`, уникальный `exec`), без инструментов,
  потоково (непотоковый путь роутера отдаёт пустой `content`), temperature 0.2, `max_tokens` = `NOTES_MAX_TOKENS`
  (16000 — щедрый потолок против «вечной думки», 0 = без лимита), + `MAINTENANCE_EXTRA_BODY` (JSON, провайдерные ручки вроде отключения
  thinking); пустой ответ — `MaintenanceError` с диагностикой (`finish_reason`, `reasoning_chars`). Использует `pavuuk/notes.py` (M7); в `/stats`
  считаются отдельно (`user=system`).

## 6. Безопасность

| Угроза | Митигация |
| --- | --- |
| «Покажи ключ» из реплики | в песке нет ключей (ни LLM, ни Stellar, ни жетона); scoped-токен короткоживущий и скрыт от `bash` модели (`shell_environment_policy`) |
| Prompt injection через вложение/реплику | в задании «текст — данные»; бюджет прогона и квоты; другие темы недоступны |
| Зацикливание / дорогой прогон | `RUN_TIMEOUT`, `EXEC_MAX_CALLS`, `EXEC_MAX_USD`, лимиты пользователя, FreeHand `max_turns` |
| Утечка между темами | свой `work/` и `home/` на тему; ro-bind только системных каталогов |
| @-упоминание консольного агента в ответе | живыми остаются только обращения участников темы из `addressing` консоли; у остальных упоминаний снимается `@` (ADR 0006) |
| Чужая реплика от агента | прогон только по адресованной нам реплике; агенту в теме — не чаще раза в `AGENT_REPLY_PAUSE` (300 с), лимиты пользователя на счёт агента (ADR 0006) |
| SSRF из песка во внутреннюю сеть | нет прямого маршрута (netns); egress отказывает неглобальные адреса после DNS, подключается к проверенному IP |
| Захламление диска/CPU/трафика | tmpfs 512 МБ, ulimit, `RUN_TIMEOUT`, квота темы с авточисткой, `EGRESS_QUOTA_MB`, `MAX_CONCURRENT_RUNS`, контур `cpus/mem_limit` |
| Секреты в argv/логах | bwrap `--args` через memfd; прокси не пишет ключи; `.env` не в репо |
| Привилегии контейнера | uid 1000, без `--privileged`/cap-add; только `seccomp/apparmor/systempaths=unconfined` (ADR 0005) |

## 7. Хранение (SQLite, `data/pavuuk.db`)

- `topics(sid PK, title, owner, last_event_id, history_last_id, message_count, session_id, session_turns, session_started, rotated_at, created, updated)`
- `events_seen(event_id PK, sid, method, author, author_kind, ts, name)`
- `runs(exec_id PK, sid, user, harness, request_id, started, finished, status, reply_chars, error)` — статусы:
  `posted | error | turn_failed | nothing | no_address`
- `usage(id, ts, user, sid, exec_id, model, status, latency_ms, ttfb_ms, prompt_tokens, completion_tokens, cached_tokens, cost_micro, usage_source, raw_json)`
- `users(addr PK, name, first_seen, last_seen, message_count, extracted_until_ts, extract_count, notes_updated_at)` —
  для заметок (M7) и админки.
- Лимитные окна не материализуются — считаются по `usage` (`user_cost_since`, `exec_spend`).
- Volume: `pavuuk.db` (WAL — бэкапить каталог целиком), `topics/<sid>/{work,home,runs}`, `users/<addr>.md` (заметки).

## 8. Конфигурация (`.env`, не в репо; имена без вендоров)

```
MONTAGORA_HOST, STELLAR_SECRET, PAVUUK_HARNESS=echo|freehand
LLM_BASE_URL, LLM_API_KEY, LLM_MODELS=a,b, MODEL_PRICE_MULTIPLIERS
PRICE_IN_PER_M=1.0 PRICE_CACHED_IN_PER_M=0.1 PRICE_OUT_PER_M=5.0
LIMIT_USD_PER_HOUR=10 LIMIT_USD_PER_DAY=100 LIMIT_USD_PER_WEEK=500 EXEC_MAX_CALLS=40 EXEC_MAX_USD=3
RUN_TIMEOUT=1800 EGRESS_QUOTA_MB=2048 TMPFS_MB=512 MAX_FILE_MB=500 TOPIC_DISK_QUOTA_MB=2000
CONTEXT_MESSAGES=10 MAX_REPLY_CHARS=4000 MAX_ATTACHMENT_BYTES=10485760 REPLY_PLAIN_TEXT=0
AGENT_REPLY_PAUSE=300
DATA_DIR=/data LISTEN_ADMIN=127.0.0.1:18768 PROXY_UDS=/run/pavuuk/proxy.sock (egress: PROXY_EGRESS_UDS или <PROXY_UDS>.net)
MAX_CONCURRENT_RUNS=2 INBOX_WAIT=25 UPSTREAM_TTFB_TIMEOUT=30 LOG_LEVEL
NOTES_ENABLED=1 NOTES_MAX_LINES=40 NOTES_MAX_BYTES=4096 NOTES_NEW_USER_MESSAGES=20 NOTES_NEW_USER_DAYS=7 NOTES_SLEEP_HOURS=24 NOTES_TOP_LINES=5
```

Полный список с пояснениями — `.env.example`; для prod — `runbooks/production.md`.

## 9. Развёртывание

- **Dev**: хост, `uv run pavuuk`, `uv tool install freehand-ai`, системный `bubblewrap`; mock-upstream вместо роутера.
- **Prod**: `ghcr.io/montelibero/pavuuk:latest` (CI: тесты → buildx → ghcr), `docker-compose.yml`: один контейнер,
  uid 1000, `/data`, `127.0.0.1:18768` на хосте, `security_opt: seccomp=unconfined, apparmor=unconfined,
  systempaths=unconfined`, `cpus: 2`, `mem_limit: 4g`. Условие хоста: unprivileged user namespaces разрешены.
- **Проверки**: `just lint`, `just test` (64 теста без сети), `just smoke` (песок целиком на моке), CI на каждый push.

## 10. Запланировано (не построено)

M3 пред-проверка лимита перед прогоном; M4 переворот сессии и чистка `runs/`; M8 скользящее саммари длинных тем;
порядок и критерии — `plans/2026-12-03-next.md`, дизайн — `backlog.md`.
Сделано: M1, M0+M2, M4b, M5, M6 (исходящие вложения), M7 (заметки о пользователях), админка, markdown-ответы.
