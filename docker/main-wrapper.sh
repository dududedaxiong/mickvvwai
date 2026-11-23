#!/bin/sh
# shellcheck shell=sh
# /opt/hermes/docker/main-wrapper.sh — wraps the container's CMD with
# the same argument-routing logic the pre-s6 entrypoint.sh used. Runs
# as /init's "main program" (Docker CMD) so it inherits stdin/stdout/
# stderr from the container. The non-PID-1 entrypoint fallback also
# execs this script directly after running the stage2 bootstrap.
#
# Env note: /init scrubs env before invoking CMD, so when this wrapper
# is launched through the supervised path it must rehydrate via
# with-contenv before touching HERMES_HOME / PATH. On the non-PID-1
# fallback path the Dockerfile env is still intact, so we skip the
# re-exec and continue directly.
#
# Routing:
#   no args                       → exec `hermes` (the default)
#   first arg is an executable    → exec it directly (sleep, bash, sh, …)
#   first arg is anything else    → run `hermes <args>` in a restart loop
#                                   (exit 75 = gateway restart request)
#
# Drop to hermes via s6-setuidgid, but skip it when already non-root.
set -e

if [ -z "${HERMES_MAIN_WRAPPER_ENV_READY:-}" ] && \
   [ -z "${HERMES_HOME:-}" ] && \
   [ -x /command/with-contenv ]; then
    export HERMES_MAIN_WRAPPER_ENV_READY=1
    exec /command/with-contenv sh "$0" "$@"
fi
unset HERMES_MAIN_WRAPPER_ENV_READY

drop() { [ "$(id -u)" = 0 ] && set -- s6-setuidgid hermes "$@"; exec "$@"; }

# Restart loop for `hermes <args>` (used for the gateway).
# The gateway exits 75 (EX_TEMPFAIL) to request a restart (e.g. /pgateway,
# :666). In a container with a supervisor (PM2/systemd/s6) the supervisor
# brings it back; in a supervisor-less container (Altare runs the
# entrypoint as a non-PID-1 child, no PM2) nothing would, so this wrapper
# restarts it itself. Any other exit code stops the container. A tight
# restart loop (5 restarts each lasting under 10s) gives up and exits 75
# so a broken gateway does not spin forever. SIGTERM/SIGINT are forwarded
# to the child so `docker stop` still shuts the gateway down cleanly.
run_hermes_loop() {
    # The wrapper runs with `set -e`; a bare `wait` returning 75 would make
    # the shell exit before the loop can restart the gateway. Turn errexit
    # off here — this function handles every exit code explicitly.
    set +e
    _quick=0
    _child=""
    _forward_term() {
        if [ -n "$_child" ]; then
            kill -TERM "$_child" 2>/dev/null
        fi
    }
    _forward_int() {
        if [ -n "$_child" ]; then
            kill -INT "$_child" 2>/dev/null
        fi
    }
    trap _forward_term TERM
    trap _forward_int INT
    while true; do
        _start=$(date +%s)
        if [ "$(id -u)" = 0 ]; then
            s6-setuidgid hermes hermes "$@" &
        else
            hermes "$@" &
        fi
        _child=$!
        wait "$_child"
        _rc=$?
        _child=""
        if [ "$_rc" -ne 75 ]; then
            trap - TERM INT
            exit "$_rc"
        fi
        _elapsed=$(($(date +%s) - _start))
        if [ "$_elapsed" -lt 10 ]; then
            _quick=$((_quick + 1))
        else
            _quick=0
        fi
        if [ "$_quick" -ge 5 ]; then
            echo "[hermes] ERROR: gateway requested restart 5 times within 10s each; stopping to avoid a restart loop." >&2
            trap - TERM INT
            exit 75
        fi
        echo "[hermes] Gateway requested restart (exit 75); restarting..." >&2
    done
}

# --- Reject the unsupported `docker run --user <uid>:<gid>` start ---
# Mirror the guard in stage2-hook.sh (cont-init). This is the surface the
# user actually sees in `docker run` output: when the container is pinned to
# an arbitrary non-root, non-hermes UID, the bootstrap was skipped and the
# baked image dirs (owned by the hermes build UID) are unwritable, so fail
# fast here with actionable guidance rather than crashing on `cd`/EACCES
# further down. See stage2-hook.sh for the full rationale.
cur_uid="$(id -u)"
if [ "$cur_uid" != 0 ] && [ "$cur_uid" != "$(id -u hermes)" ]; then
    cat >&2 <<EOF
[hermes] ERROR: container started with --user $cur_uid (an arbitrary, non-hermes UID) — not supported.

To make container-written files match your HOST user, don't use --user.
Start as root (the default) and pass your host UID/GID instead:

    docker run -e HERMES_UID=\$(id -u) -e HERMES_GID=\$(id -g) ...

NAS users (Synology / unRAID / UGOS) can use the PUID/PGID aliases:

    docker run -e PUID=\$(id -u) -e PGID=\$(id -g) ...

The image remaps the hermes user to that UID/GID at boot and chowns the data
volume, so files land owned by your host user — the same outcome --user gave,
without breaking the s6 supervision tree.
EOF
    exit 1
fi

# HOME comes through with-contenv as /root (the /init context). Override
# to the hermes user's home before dropping privileges so libraries that
# resolve paths via $HOME (e.g. discord lockfile under XDG_STATE_HOME)
# don't try to write to /root.
export HOME=/opt/data

# Save the Docker -w (or default) working directory before init
# scripts cd to /opt/data, so the container starts in the
# directory the user requested.
_hermes_orig_cwd="${HERMES_ORIG_CWD:-$PWD}"

cd /opt/data

# Restore the original working directory before handing off to
# the user's command so `hermes chat` starts in the Docker -w
# directory, not /opt/data.
cd "$_hermes_orig_cwd"

if [ $# -eq 0 ]; then
    drop hermes
fi

# A leading flag is a hermes global option (`-p <profile> gateway run`), never an executable:
# `command -v -p` parses -p as an option to `command` itself and succeeds, so the wrapper exec'd
# "-p" and the container restart-looped.
case "$1" in
    -*) ;;
    *)
        if command -v "$1" >/dev/null 2>&1; then
            # Bare executable — pass through directly.
            drop "$@"
        fi
        ;;
esac

# Hermes subcommand pass-through, with a restart loop: the gateway exits 75
# to request a restart, and this wrapper restarts it (see run_hermes_loop).
run_hermes_loop "$@"
