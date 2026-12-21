#!/usr/bin/env bash
# Knowledge-Center — one-shot restart of all services (Linux port of
# restart-all.cmd).
#
# Order: stop all (subspaces via Manager API -> main/manager by port) ->
# start Manager -> start subspaces via API -> start main space -> health table.
#
# Space list comes from the Manager API, not a hardcoded list.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANAGER="${MANAGER:-http://127.0.0.1:9630}"
MAIN_PORT="${MAIN_PORT:-9621}"

# ---- admin key (break-glass realm) ----------------------------------------
ADMIN_KEY=""
if [ -f "$ROOT_DIR/.env" ]; then
    ADMIN_KEY="$(awk -F= '/^MANAGER_ADMIN_KEY=/{print $2; exit}' "$ROOT_DIR/.env" | tr -d '\r')"
fi
if [ -z "$ADMIN_KEY" ]; then
    echo "ERROR: root .env has no MANAGER_ADMIN_KEY — cannot manage subspaces." >&2
    exit 1
fi
auth=(-H "X-API-Key: $ADMIN_KEY")

# ---- helpers ---------------------------------------------------------------
wait_http() { # url tries name
    local url="$1" tries="$2" name="$3"
    for i in $(seq 1 "$tries"); do
        if curl -sf -o /dev/null --max-time 2 "$url"; then
            echo "  $name ready (probe $i)"
            return 0
        fi
        sleep 2
    done
    echo "  WARN: $name not ready after $tries probes" >&2
    return 1
}

wait_port_free() { # port tries name
    local port="$1" tries="$2" name="$3"
    for i in $(seq 1 "$tries"); do
        if ! (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
            echo "  $name port freed (probe $i)"
            return 0
        fi
        exec 3>&- 3<&- 2>/dev/null || true
        sleep 2
    done
    echo "  WARN: port $port still in use after $tries probes" >&2
    return 1
}

kill_port() { # port
    local pids
    pids=$(lsof -t -iTCP:"$1" -sTCP:LISTEN 2>/dev/null || true)
    [ -n "$pids" ] && kill -9 $pids 2>/dev/null || true
}

port_healthy() { # port
    [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$1/health" 2>/dev/null)" = "200" ]
}

status_table() {
    echo
    echo "==================== 重启结果 ===================="
    for port in "$MAIN_PORT" 9622 9623; do
        if port_healthy "$port"; then st=healthy; else st=UNHEALTHY; fi
        printf '  %-5s %s\n' "$port" "$st"
    done
    if curl -sf -o /dev/null --max-time 3 "$MANAGER/api/manager/health"; then st=healthy; else st=UNHEALTHY; fi
    printf '  %-5s %s   (Space Manager)\n' 9630 "$st"
    echo "=================================================="
}

# ---- phase 1: stop everything ---------------------------------------------
echo "[1/4] 停止全部服务..."
# subspace names from the Manager API (survives space renames)
SPACES="$(curl -sf --max-time 10 "${auth[@]}" "$MANAGER/api/spaces" 2>/dev/null \
    | python3 -c "import json,sys; print(' '.join(s['name'] for s in json.load(sys.stdin).get('spaces',[]) if not s.get('protected')))" 2>/dev/null || true)"
for s in $SPACES; do
    curl -sf --max-time 20 -X POST "${auth[@]}" "$MANAGER/api/spaces/$s/stop" >/dev/null 2>&1 || true
done
# main space + manager: kill by port (main is protected, no API stop)
kill_port "$MAIN_PORT"
kill_port 9630
wait_port_free 9622 10 proj_a
wait_port_free 9623 10 jira_bill
sleep 2

# ---- phase 2: start Manager ------------------------------------------------
echo "[2/4] 启动 Space Manager (9630)..."
"$ROOT_DIR/deploy/start-manager.sh"
if ! wait_http "$MANAGER/api/manager/health" 60 "Manager"; then
    echo "ERROR: Manager not ready — aborting (avoiding blind requests to a dead port)." >&2
    status_table
    exit 1
fi

# ---- phase 3: start subspaces via API (with 000-retry) ---------------------
echo "[3/4] 启动子空间..."
for s in $SPACES; do
    for try in 1 2 3; do
        code=$(curl -s --max-time 15 -o /dev/null -w '%{http_code}' -X POST "${auth[@]}" "$MANAGER/api/spaces/$s/start" 2>/dev/null || echo 000)
        echo "  $s start HTTP $code"
        [ "$code" != "000" ] && break
        sleep 5
    done
done
# wait for each subspace port (all ports 9622..9699 found in /api/spaces)
SUBPORTS="$(curl -sf --max-time 10 "${auth[@]}" "$MANAGER/api/spaces" 2>/dev/null \
    | python3 -c "import json,sys; print(' '.join(str(s['port']) for s in json.load(sys.stdin).get('spaces',[]) if not s.get('protected')))" 2>/dev/null || true)"
for p in $SUBPORTS; do
    name=$(curl -sf --max-time 10 "${auth[@]}" "$MANAGER/api/spaces" 2>/dev/null \
        | python3 -c "import json,sys; print(next((s['name'] for s in json.load(sys.stdin)['spaces'] if s['port']==$p), $p))" 2>/dev/null || echo "$p")
    for i in $(seq 1 45); do
        if port_healthy "$p"; then echo "  $name ready (probe $i)"; break; fi
        sleep 2
    done
done

# ---- phase 4: main space ----------------------------------------------------
echo "[4/4] 启动主空间 ($MAIN_PORT)..."
if [ -x "$ROOT_DIR/.venv/bin/lightrag-server" ]; then
    SERVER="$ROOT_DIR/.venv/bin/lightrag-server"
else
    SERVER="$(command -v lightrag-server)"
fi
# main space runs from the repo root with the root .env (its own "space" IS the root).
# Cloud single-port mode (MANAGER_PUBLIC_URL set): main must serve its routes under
# /s/main natively (LIGHTRAG_API_PREFIX), matching the Manager's proxy pass-through.
MAIN_PREFIX=""
if grep -q '^MANAGER_PUBLIC_URL=' "$ROOT_DIR/.env" 2>/dev/null; then
    MAIN_PREFIX="LIGHTRAG_API_PREFIX=/s/main"
fi
if command -v systemd-run >/dev/null 2>&1 && systemctl is-system-running >/dev/null 2>&1; then
    if [ -n "$MAIN_PREFIX" ]; then
        systemd-run --unit=kc-main --collect \
            --working-directory="$ROOT_DIR" \
            --setenv=PYTHONUTF8=1 \
            --setenv=LIGHTRAG_API_PREFIX=/s/main \
            "$SERVER" >> "$ROOT_DIR/deploy/logs/server.log" 2>&1 || true
    else
        systemd-run --unit=kc-main --collect \
            --working-directory="$ROOT_DIR" \
            --setenv=PYTHONUTF8=1 \
            "$SERVER" >> "$ROOT_DIR/deploy/logs/server.log" 2>&1 || true
    fi
else
    (cd "$ROOT_DIR" && PYTHONUTF8=1 $MAIN_PREFIX nohup "$SERVER" >> deploy/logs/server.log 2>&1 &)
fi
for i in $(seq 1 45); do
    if port_healthy "$MAIN_PORT"; then echo "  main ready (probe $i)"; break; fi
    sleep 2
done

status_table
echo "完成。日志位置见 deploy/README.md"
