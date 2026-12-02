#!/bin/bash
# Pterodactyl entrypoint for Hermes Agent. Runs as the Wings user. Hermes keeps everything (config.yaml, .env,
# SOUL.md, sessions, memories, skills, logs) in /home/container/.hermes, the normal ~/.hermes layout.
# console.py then syncs the panel's variables with Hermes, starts the gateway if HERMES_GATEWAY=1, and turns
# console input into chat with Hermes.
set -u

cd /home/container || exit 1
export TZ="${TZ:-UTC}"
export HOME=/home/container HERMES_HOME=/home/container/.hermes
INSTALL_DIR=/opt/hermes
LOG() { printf '\033[1m\033[33m[hermes-egg]\033[0m %s\n' "$*"; }

mkdir -p "$HERMES_HOME" && cd "$HERMES_HOME" || exit 1
mkdir -p backups cron sessions logs/gateways hooks memories skills skins plans workspace home pairing \
         platforms/pairing "${XDG_RUNTIME_DIR:-/tmp/hermes-runtime}"
chmod 0700 "${XDG_RUNTIME_DIR:-/tmp/hermes-runtime}" 2>/dev/null || true

# First start: the same seed files the upstream image copies.
[ -f .env ] || (umask 077 && cp "$INSTALL_DIR/.env.example" .env)
[ -f config.yaml ] || cp "$INSTALL_DIR/cli-config.yaml.example" config.yaml
[ -f SOUL.md ] || cp "$INSTALL_DIR/docker/SOUL.md" SOUL.md
chmod 600 .env 2>/dev/null || true

# The API server listens on the primary allocation. These three stay panel-side: a copy in .env would win.
export API_SERVER_ENABLED=true
export API_SERVER_HOST=0.0.0.0
export API_SERVER_PORT="${SERVER_PORT:-8642}"
for v in API_SERVER_PORT API_SERVER_HOST API_SERVER_ENABLED; do
  if grep -q "^$v=" .env 2>/dev/null; then LOG "warning: $v is set in .hermes/.env and overrides the server's port"; fi
done

# Config-schema migrations, as the upstream boot runs them.
if [ -f "$INSTALL_DIR/scripts/docker_config_migrate.py" ]; then
  "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/scripts/docker_config_migrate.py" \
    || LOG "warning: config migration failed; continuing"
fi

cd /home/container || exit 1
LOG "$(hermes --version 2>/dev/null | head -1) · HERMES_HOME=$HERMES_HOME · gateway: ${HERMES_GATEWAY:-0}"

# Expand {{VAR}} in the startup command the way Pterodactyl's images do. `hermes` = the normal run.
PARSED=$(echo "${STARTUP:-hermes}" | sed -e 's/{{/${/g' -e 's/}}/}/g' | eval echo "$(cat -)")
printf '\033[1m\033[33mcontainer@pterodactyl~ \033[0m%s\n' "$PARSED"
# shellcheck disable=SC2086
exec "$INSTALL_DIR/.venv/bin/python" -u /console.py ${PARSED}
