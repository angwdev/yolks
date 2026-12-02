# Hermes Agent (Nous Research) for Pterodactyl.
#
# The upstream image boots through s6-overlay as root and drops to its own `hermes` user. Wings runs every
# server container as its own non-root user with the server's files at /home/container, so this image skips
# s6 and runs Hermes directly, with HERMES_HOME=/home/container/.hermes. Hermes itself is unchanged: /opt/hermes from the upstream image.

ARG HERMES_TAG=latest
FROM nousresearch/hermes-agent:${HERMES_TAG}

LABEL org.opencontainers.image.source="https://github.com/angwdev/yolks"
LABEL org.opencontainers.image.description="Hermes Agent for Pterodactyl (non-root, data in /home/container)"
LABEL org.opencontainers.image.licenses=MIT

USER root
# /usr/bin/tini in the upstream image is a shim that boots s6; replace it with the real tini so PID 1 reaps
# the agent's child processes (MCP servers, browsers, shells).
RUN apt-get update \
    && apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-overwrite tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -d /home/container -m container \
    && chmod 1777 /tmp

ENV USER=container \
    HOME=/home/container \
    HERMES_HOME=/home/container/.hermes \
    HERMES_WRITE_SAFE_ROOT=/home/container \
    XDG_RUNTIME_DIR=/tmp/hermes-runtime \
    PATH=/opt/hermes/bin:/opt/hermes/.venv/bin:/home/container/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

COPY --chmod=0755 ./entrypoint.sh /entrypoint.sh
COPY --chmod=0755 ./console.py /console.py

USER container
WORKDIR /home/container
ENTRYPOINT []
CMD ["/usr/bin/tini", "-g", "--", "/bin/bash", "/entrypoint.sh"]
