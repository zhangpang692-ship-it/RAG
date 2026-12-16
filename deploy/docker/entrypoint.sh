#!/bin/sh
# Knowledge-Center Manager container entrypoint.
#
# The image ships root-owned /app (the venv) and bind-mounts the host's
# deploy/ directory at /opt/app/deploy (spaces data, manager code, logs).
# On the first boot (or after a host-side chown-less file copy) the mounted
# tree may be root-owned; drop to uid 1000 after fixing ownership so the
# Manager and the space servers it spawns can write their data.
set -e

DEPLOY_DIR=/opt/app/deploy

if [ "$(id -u)" = "0" ]; then
    # Only chown the MOUNTED tree (spaces/logs/data) — never /app (venv is
    # image-owned and read-only in spirit).
    mkdir -p "$DEPLOY_DIR/logs" "$DEPLOY_DIR/spaces" /app/data/tiktoken
    chown -R lightrag:lightrag "$DEPLOY_DIR" /app/data || true
    exec gosu lightrag:lightrag "$@"
fi

exec "$@"
