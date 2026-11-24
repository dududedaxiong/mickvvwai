#!/usr/bin/env bash
# Manage the Python-installed mickvvwai gateway (nohup + pidfile).
# For hosts without systemd (proot / Nodaroo / plain Linux). With systemd,
# use install/python/mickvvwai-gateway-python.service instead.
#
# Usage: gateway-python.sh {start|stop|restart|status|logs [N]}
#
# Env overrides: MICKVVWAI_DIR (default ~/mickvvwai),
#   HERMES_HOME (default ~/.hermes)
#
# Launch contract (same as the desktop-payload gateway, only the venv
# provenance differs): repo root on PYTHONPATH, HERMES_SITE set, and
#   <venv>/bin/python -m gateway.run
set -euo pipefail

DIR="${MICKVVWAI_DIR:-$HOME/mickvvwai}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
VENV="$DIR/.venv"
PYTHON="$VENV/bin/python"
LOG="$HERMES_HOME/logs/gateway.out"
PIDFILE="$HERMES_HOME/gateway.pid"

die() { printf '[gateway-python] ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf '[gateway-python] %s\n' "$*"; }

check_layout() {
    [ -x "$PYTHON" ] || die "venv python not found at $PYTHON — run install-python.sh first"
    [ -f "$DIR/gateway/run.py" ] || die "$DIR does not look like a mickvvwai checkout (no gateway/run.py)"
    mkdir -p "$HERMES_HOME/logs"
}

pid_alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }

running_pid() {
    if [ -f "$PIDFILE" ]; then
        local pid
        pid="$(cat "$PIDFILE" 2>/dev/null || true)"
        pid_alive "$pid" && { printf '%s' "$pid"; return 0; }
    fi
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -f "gateway.run" 2>/dev/null | head -n 1 || true
    fi
    return 0
}

stop_existing() {
    local pid
    pid="$(running_pid)"
    [ -z "$pid" ] && return 0
    log "stopping existing gateway (pid $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        pid_alive "$pid" || break
        sleep 1
    done
    if pid_alive "$pid"; then
        log "still alive after 10s — forcing..."
        kill -9 "$pid" 2>/dev/null || true
        sleep 2
    fi
    rm -f "$PIDFILE"
}

do_start() {
    check_layout
    stop_existing
    log "clearing stale __pycache__ under $DIR..."
    find "$DIR" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
    log "starting gateway (log: $LOG)..."
    cd "$DIR"
    HERMES_SITE="$DIR" PYTHONPATH="$DIR" HERMES_HOME="$HERMES_HOME" \
        nohup "$PYTHON" -m gateway.run > "$LOG" 2>&1 &
    local pid=$!
    echo "$pid" > "$PIDFILE"
    sleep 5
    if pid_alive "$pid"; then
        log "gateway started, pid=$pid"
    else
        log "start failed — last log lines:"
        tail -n 50 "$LOG" 2>/dev/null || true
        rm -f "$PIDFILE"
        exit 1
    fi
}

do_stop() {
    local pid
    pid="$(running_pid)"
    if [ -z "$pid" ]; then
        log "gateway is not running"
        rm -f "$PIDFILE"
        return 0
    fi
    stop_existing
    log "gateway stopped"
}

do_status() {
    local pid
    pid="$(running_pid)"
    if [ -n "$pid" ]; then
        local up="?"
        command -v ps >/dev/null 2>&1 && up="$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ')"
        log "gateway running, pid=$pid, uptime=$up"
    else
        log "gateway is not running"
    fi
    if [ -f "$LOG" ]; then
        log "last log lines:"
        tail -n 5 "$LOG"
    fi
}

do_logs() {
    [ -f "$LOG" ] || die "no log file yet at $LOG"
    tail -n "${1:-100}" "$LOG"
}

case "${1:-}" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; do_start ;;
    status)  do_status ;;
    logs)    do_logs "${2:-100}" ;;
    -h|--help|"")
        echo "Usage: gateway-python.sh {start|stop|restart|status|logs [N]}"
        echo "Env: MICKVVWAI_DIR (default ~/mickvvwai), HERMES_HOME (default ~/.hermes)"
        [ -z "${1:-}" ] && exit 1 || exit 0
        ;;
    *) die "unknown command: $1 (see --help)" ;;
esac
