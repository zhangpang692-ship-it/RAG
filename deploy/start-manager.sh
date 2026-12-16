#!/usr/bin/env bash
# Knowledge-Center Manager starter (bare-metal/systemd-less fallback).
#
# Production on Linux: prefer the systemd unit (kc-manager.service) or
# docker compose (deploy/docker/). This script is the nohup equivalent of
# start-manager.cmd.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_DIR="$ROOT_DIR/deploy"

mkdir -p "$DEPLOY_DIR/logs"
cd "$DEPLOY_DIR"

# PYTHON from venv if present, else system python3
if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PY="$ROOT_DIR/.venv/bin/python"
else
    PY="$(command -v python3)"
fi

echo "Starting Space Manager ... logs: deploy/logs/manager.log"
nohup "$PY" space_manager.py >> logs/manager.log 2>&1 &
echo "manager pid: $!"
