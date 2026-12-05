#!/usr/bin/env bash
# Start everything Kiakia needs with ONE command.
#
#   ./scripts/start.sh          real mode: database + API + live Telegram watcher + triage agent + web app
#   ./scripts/start.sh --demo   demo mode: separate demo database with fake customers, offline (ADR 0008)
#
# Press Ctrl+C once to stop everything.
set -euo pipefail
cd "$(dirname "$0")/.."

DEMO=0
[[ "${1:-}" == "--demo" ]] && DEMO=1

say()  { printf "\033[1m%s\033[0m\n" "$*"; }
fail() { printf "\033[31m✖ %s\033[0m\n" "$*" >&2; exit 1; }

# --- 0. Tools -------------------------------------------------------------
command -v docker >/dev/null || fail "Docker is not installed."
command -v uv >/dev/null || fail "uv is not installed (see README)."
command -v npm >/dev/null || fail "npm is not on your PATH (open a new terminal so nvm loads Node 22)."
# The database lives in a Docker volume on this disk: disk encryption protects it if the laptop
# is lost (ADR 0014). Kiakia also encrypts contact details itself, but not messages.
if command -v fdesetup >/dev/null && ! fdesetup status 2>/dev/null | grep -q "On"; then
  printf "\033[33m⚠ FileVault is off: turn it on in System Settings → Privacy & Security, so a lost laptop doesn't expose customers' messages.\033[0m\n"
fi
[[ -f .env ]] || fail "No .env file. Copy .env.example to .env and fill it in."
# Python reads and checks .env and hands back only what this script needs, shell-quoted. We never
# `source .env`: that runs it as shell code, so a $ or ` in a password would be executed (ARC-14).
demo_flag=(); [[ $DEMO == 1 ]] && demo_flag=(--demo)
SETTINGS=$(uv run --quiet python -m kiakia.cli start-env "${demo_flag[@]+"${demo_flag[@]}"}") \
  || fail "Your .env has a problem (see above). Compare it with .env.example."
eval "$SETTINGS"; unset SETTINGS

for port in 8000 5173; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    fail "Port $port is already in use (is Kiakia already running in another terminal?). Stop it with Ctrl+C there first."
  fi
done

# --- 1. Database ----------------------------------------------------------
if command -v colima >/dev/null && ! colima status >/dev/null 2>&1; then
  say "▶ Starting Docker (Colima)…"; colima start
fi
say "▶ Starting PostgreSQL…"
if docker compose version >/dev/null 2>&1; then docker compose up -d db
elif command -v docker-compose >/dev/null; then docker-compose up -d db
elif docker inspect kiakia-db >/dev/null 2>&1; then docker start kiakia-db >/dev/null
else
  docker run -d --name kiakia-db -e POSTGRES_USER="$POSTGRES_USER" -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
    -e POSTGRES_DB="$POSTGRES_DB" -p "127.0.0.1:${POSTGRES_PORT:-55432}:5432" -v kiakia_pgdata:/var/lib/postgresql/data \
    postgres:16 >/dev/null
fi
for _ in $(seq 1 30); do
  docker exec kiakia-db pg_isready -q -U "$POSTGRES_USER" && break; sleep 1
done
docker exec kiakia-db pg_isready -q -U "$POSTGRES_USER" || fail "PostgreSQL did not start. Try: colima restart"

if [[ $DEMO == 1 ]]; then
  export POSTGRES_DB=kiakia_demo KIAKIA_DEMO=1  # environment variables win over .env
  if ! docker exec kiakia-db psql -U "$POSTGRES_USER" -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname='kiakia_demo'" | grep -q 1; then
    docker exec kiakia-db psql -q -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE kiakia_demo"
  fi
fi

say "▶ Local secrets: API token + database password (.kiakia/.env, only for this computer)…"
uv run --quiet python -m kiakia.infrastructure.local_secrets

say "▶ Database migrations…"
uv run --quiet alembic upgrade head

# The app connects as kiakia_app, which can read and write rows but not change or drop tables
# (ADR 0014). Migrations above ran as the owner. The password comes from .kiakia/.env and goes
# to psql through stdin, so it never appears in a process list.
say "▶ Least-privilege database role (kiakia_app)…"
APP_PW=$(grep '^KIAKIA_DB_APP_PASSWORD=' .kiakia/.env | cut -d= -f2-)
docker exec -i kiakia-db psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null <<SQL
\set pw '$APP_PW'
SELECT format('CREATE ROLE kiakia_app LOGIN PASSWORD %L', :'pw')
  WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kiakia_app') \gexec
SELECT format('ALTER ROLE kiakia_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'pw') \gexec
GRANT CONNECT ON DATABASE "$POSTGRES_DB" TO kiakia_app;
GRANT USAGE ON SCHEMA public TO kiakia_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO kiakia_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO kiakia_app;
REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM kiakia_app;
SQL
unset APP_PW

if [[ $DEMO == 1 ]]; then
  say "▶ Filling the demo database with fake customers…"
  uv run --quiet python -m kiakia.cli seed-demo
fi
say "▶ Encrypting customer details and deleting expired records…"
uv run --quiet python -m kiakia.cli secure-data

# --- 2. App processes -----------------------------------------------------
pids=()
cleanup() {
  say $'\n■ Stopping Kiakia…'
  for p in "${pids[@]}"; do pkill -P "$p" 2>/dev/null || true; kill "$p" 2>/dev/null || true; done
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

# Background workers restart by themselves if they stop (review ERR-9): after 5 s, then 10, 20 …
# up to 60 s. Exit code 2 means retrying can't help (wrong settings, a refused token or
# password), so we say so and leave it stopped instead of looping.
supervise() {
  local name=$1; shift
  local delay=5 code
  while true; do
    "$@" && code=0 || code=$?
    if [[ $code == 2 ]]; then say "✖ $name stopped: fix the error above, then restart Kiakia."; return; fi
    say "⚠ $name stopped (exit $code); restarting in ${delay} s…"
    sleep "$delay"
    delay=$(( delay * 2 > 60 ? 60 : delay * 2 ))
  done
}

say "▶ API on http://localhost:8000 …"
uv run --quiet uvicorn kiakia.api.app:create_app_from_env --factory --host 127.0.0.1 --port 8000 --log-level warning &
api_pid=$!
pids+=($api_pid)

if [[ $DEMO == 0 ]]; then
  say "▶ Live Telegram watcher…"
  supervise "Telegram watcher" uv run --quiet python -m kiakia.cli watch &
  pids+=($!)
  if [[ -n "${EMAIL_ADDRESS:-}" ]]; then
    say "▶ Live email watcher ($EMAIL_ADDRESS)…"
    supervise "Email watcher" uv run --quiet python -m kiakia.cli watch --channel email &
    pids+=($!)
  fi
fi

if [[ "$KIAKIA_AGENT" != "off" ]]; then
  say "▶ Triage agent ($KIAKIA_AGENT): priorities + suggested replies, never sends (ADR 0011)…"
  supervise "Triage agent" uv run --quiet python -m kiakia.cli triage --watch &
  pids+=($!)
fi

say "▶ Web app…"
[[ -d web/node_modules ]] || npm --prefix web install --silent
npm --prefix web run dev --silent -- --port 5173 --strictPort >/dev/null &
web_pid=$!
pids+=($web_pid)

# Only say "running" once both answer (the API checks the database in /health)
for _ in $(seq 1 30); do curl -sf -o /dev/null http://localhost:8000/health && break; sleep 1; done
curl -sf -o /dev/null http://localhost:8000/health || { say "✖ The API didn't start: see the error above."; exit 1; }
for _ in $(seq 1 30); do curl -s -o /dev/null http://localhost:5173/ && break; sleep 1; done
echo
if [[ $DEMO == 1 ]]; then
  say "🎬 Kiakia DEMO is running: open http://localhost:5173  (fake customers, nothing is sent)"
else
  say "⚡ Kiakia is running: open http://localhost:5173  (new Telegram${EMAIL_ADDRESS:+ and email} messages appear live)"
fi
say "   API docs: http://localhost:8000/docs   ·   Press Ctrl+C to stop everything."
# If the API or the web app stops, say so and stop everything, instead of leaving a half-working
# Kiakia that looks fine (macOS bash 3.2 has no `wait -n`, so we check every 2 s).
while kill -0 "$api_pid" 2>/dev/null && kill -0 "$web_pid" 2>/dev/null; do sleep 2; done
kill -0 "$api_pid" 2>/dev/null || say "✖ The API stopped: see the error above."
kill -0 "$web_pid" 2>/dev/null || say "✖ The web app stopped: see the error above."
exit 1
