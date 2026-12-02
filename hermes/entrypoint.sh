#!/bin/bash
# Pterodactyl entrypoint for Hermes Agent. Runs as the Wings user; everything Hermes keeps (config.yaml, .env,
# SOUL.md, sessions, memories, skills, logs) lives in /home/container, the server's folder in the panel.
#
# Panel variables it applies on every start (empty = leave the file alone):
#   HERMES_PROVIDER, HERMES_MODEL, HERMES_BASE_URL  -> config.yaml model.provider / model.default / model.base_url
#   PROVIDER_API_KEY                                -> exported as <PROVIDER>_API_KEY (e.g. OPENROUTER_API_KEY)
#   MMCP_URL, MMCP_TOKEN                            -> config.yaml mcp_servers.mmcp (token kept as ${MMCP_TOKEN})
#   API_SERVER_KEY                                  -> the OpenAI-compatible API server on the primary port
set -u

cd /home/container || exit 1
export TZ="${TZ:-UTC}"
export HOME=/home/container HERMES_HOME=/home/container
INSTALL_DIR=/opt/hermes
LOG() { printf '\033[1m\033[33m[hermes-egg]\033[0m %s\n' "$*"; }

mkdir -p backups cron sessions logs/gateways hooks memories skills skins plans workspace home pairing \
         platforms/pairing "${XDG_RUNTIME_DIR:-/tmp/hermes-runtime}"
chmod 0700 "${XDG_RUNTIME_DIR:-/tmp/hermes-runtime}" 2>/dev/null || true

# First start: the same seed files the upstream image copies.
[ -f .env ] || (umask 077 && cp "$INSTALL_DIR/.env.example" .env)
[ -f config.yaml ] || cp "$INSTALL_DIR/cli-config.yaml.example" config.yaml
[ -f SOUL.md ] || cp "$INSTALL_DIR/docker/SOUL.md" SOUL.md
chmod 600 .env 2>/dev/null || true

# Hermes loads .env with override=True, so a line there beats the panel variable. Warn instead of editing it.
for v in API_SERVER_KEY API_SERVER_PORT API_SERVER_HOST API_SERVER_ENABLED; do
  if grep -q "^$v=" .env 2>/dev/null; then LOG "warning: $v is set in .env and overrides the panel variable"; fi
done

# --- API server on the primary allocation ---
export API_SERVER_ENABLED=true
export API_SERVER_HOST="${API_SERVER_HOST:-0.0.0.0}"
export API_SERVER_PORT="${SERVER_PORT:-8642}"
if [ -z "${API_SERVER_KEY:-}" ] || [ "${#API_SERVER_KEY}" -lt 16 ]; then
  LOG "API_SERVER_KEY must be at least 16 characters (set it in Startup). Generate one with: openssl rand -hex 32"
  exit 1
fi

# --- Model provider ---
set_cfg() { hermes config set "$1" "$2" >/dev/null 2>&1 || LOG "warning: could not set $1"; }
if [ -n "${HERMES_PROVIDER:-}" ]; then set_cfg model.provider "$HERMES_PROVIDER"; fi
if [ -n "${HERMES_MODEL:-}" ]; then set_cfg model.default "$HERMES_MODEL"; fi
if [ -n "${HERMES_BASE_URL:-}" ]; then set_cfg model.base_url "$HERMES_BASE_URL"; fi
if [ -n "${PROVIDER_API_KEY:-}" ]; then
  provider="${HERMES_PROVIDER:-}"
  case "$provider" in
    ""|auto|custom) set_cfg model.api_key '${PROVIDER_API_KEY}' ;;
    gemini) export GEMINI_API_KEY="$PROVIDER_API_KEY" ;;
    zai) export ZAI_API_KEY="$PROVIDER_API_KEY" ;;
    huggingface) export HF_TOKEN="$PROVIDER_API_KEY" ;;
    *) name="$(printf '%s' "$provider" | tr 'a-z-' 'A-Z_')_API_KEY"; export "$name=$PROVIDER_API_KEY" ;;
  esac
fi

# --- MMCP as an MCP server (the token stays in the panel; config.yaml only holds ${MMCP_TOKEN}) ---
# Without a token every connect is a 401, which trips MMCP's per-address lockout: skip until both are set.
if [ -n "${MMCP_URL:-}" ] && [ -n "${MMCP_TOKEN:-}" ]; then
  set_cfg mcp_servers.mmcp.url '${MMCP_URL}'
  set_cfg mcp_servers.mmcp.headers.Authorization 'Bearer ${MMCP_TOKEN}'
elif [ -n "${MMCP_URL:-}" ]; then
  LOG "MMCP_URL is set but MMCP_TOKEN is empty: not adding the mmcp MCP server"
fi

# Config-schema migrations, as the upstream boot runs them.
if [ -f "$INSTALL_DIR/scripts/docker_config_migrate.py" ]; then
  "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/scripts/docker_config_migrate.py" \
    || LOG "warning: config migration failed; continuing"
fi

LOG "Hermes $(hermes --version 2>/dev/null | head -1)"
LOG "API server: http://${API_SERVER_HOST}:${API_SERVER_PORT}/v1 (model name: ${API_SERVER_MODEL_NAME:-hermes-agent})"

# Expand {{VAR}} in the startup command the way Pterodactyl's images do, then hand PID 1 to Hermes.
PARSED=$(echo "${STARTUP:-hermes gateway run -v --replace --external-supervisor}" | sed -e 's/{{/${/g' -e 's/}}/}/g' | eval echo "$(cat -)")
printf '\033[1m\033[33mcontainer@pterodactyl~ \033[0m%s\n' "$PARSED"
# shellcheck disable=SC2086
exec env ${PARSED}
