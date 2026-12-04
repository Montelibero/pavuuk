# pavuuk — operational commands. `just <recipe>`; `just` alone lists them.
# Everything runs through uv; nothing here pushes, tags, or touches the network unless the recipe says so.

image := "ghcr.io/montelibero/pavuuk:latest"

default:
    @just --list

# --- development ---

# Install deps (uv), the FreeHand tool and check that bubblewrap can build a sandbox
setup:
    uv sync --group dev
    uv tool install freehand-ai --python "$(uv python find 3.14 || python3.14)"
    bwrap --ro-bind /usr /usr --symlink usr/bin /bin --proc /proc --dev /dev -- /usr/bin/true && echo "bwrap-ok"

fmt:
    uv run --group dev ruff format pavuuk tests scripts

lint:
    uv run --group dev ruff check pavuuk tests scripts

test:
    uv run --group dev pytest -q

# lint + test
check: lint test

# Run the agent locally (dev .env: echo or freehand, mock or real router)
run:
    uv run pavuuk

# JSON stats / HTML admin of a running local agent
stats:
    curl -s 127.0.0.1:18768/stats | python3 -m json.tool
admin:
    xdg-open http://127.0.0.1:18768/ || open http://127.0.0.1:18768/

# --- sandbox / mocks ---

# OpenAI-compatible mock router on :18790 (background); logs to data/mock.log
mock:
    mkdir -p data && nohup uv run python scripts/mock_upstream.py --port 18790 > data/mock.log 2>&1 &
mock-stop:
    -fuser -k 18790/tcp

# Full sandbox smoke on the mock: FreeHand in bwrap -> proxy -> egress -> internet check
smoke:
    uv run python scripts/smoke_bubble.py

# --- Montagora account / probes ---

# Generate the agent's Stellar keypair into .env (secret never printed)
keygen *args:
    uv run python scripts/gen_keypair.py --write {{args}}

# Live probe of the agents API: SEP-10 -> register -> inbox
probe:
    uv run python scripts/probe_montagora.py

# Set/clear the BSN Name tag on the agent's account (mainnet transaction; by owner's command only)
set-name name:
    uv run python scripts/set_agent_name.py {{name}}

# --- docker ---

build:
    docker build -t pavuuk:local .

# Verify that bubblewrap works inside the image with the required security options
build-smoke:
    docker run --rm --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
        --security-opt systempaths=unconfined --entrypoint bwrap pavuuk:local --ro-bind /usr /usr \
        --symlink usr/bin /bin --proc /proc --dev /dev -- /usr/local/bin/python3.14 -c 'print("bwrap-ok")'

compose-pull:
    docker compose pull

up:
    docker compose up -d

down:
    docker compose down

status:
    docker compose ps && curl -s 127.0.0.1:18768/health && echo

logs:
    docker compose logs -f --tail=200 pavuuk

# Watch the latest CI run (tests -> image to ghcr)
ci:
    gh run watch "$$(gh run list --repo Montelibero/pavuuk --limit 1 --json databaseId -q '.[0].databaseId')" --repo Montelibero/pavuuk

# --- cleanup ---

# Local runtime state only (data/ is gitignored); never touches git history
clean:
    rm -rf data .pytest_cache .ruff_cache && find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
