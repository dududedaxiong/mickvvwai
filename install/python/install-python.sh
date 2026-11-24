#!/usr/bin/env bash
# mickvvwai — Python install (proot / Nodaroo / plain Linux).
#
# ADDITIVE install method, alongside the existing ones (nothing below
# changes them):
#   1. Desktop AppImage / desktop app bundle
#   2. Docker image (ghcr.io/dududedaxiong/mickvvwai:altare)
#   3. Upstream `scripts/install.sh` (full PM-managed source install)
#   4. THIS script — plain uv + CPython + `uv sync`, no root needed.
#
# What it does on a fresh host:
#   1. installs uv (official installer) if missing
#   2. fetches standalone CPython 3.14 (the only version the repo lock covers)
#   3. clones https://github.com/dududedaxiong/mickvvwai.git (branch main)
#   4. creates .venv and installs hermes-agent editable + locked deps
#      (core + the `messaging` extra, which the Telegram gateway needs)
#   5. seeds an empty HERMES_HOME skeleton (no secrets, no config overwrite)
#   6. runs offline smoke checks (python version, hermes_cli + telegram imports)
#
# What it does NOT do:
#   - does not touch the desktop or Docker installs
#   - does not write any secret, token or key (you add TELEGRAM_BOT_TOKEN
#     to $HERMES_HOME/.env yourself, mode 600)
#   - does not start the gateway (use gateway-python.sh start after configuring)
#   - does not modify your shell rc files (it prints the PATH line to add)
#
# Usage:
#   bash install-python.sh [--dir PATH] [--branch NAME] [--hermes-home PATH]
#                          [--update] [--dry-run]
#
# Env overrides: MICKVVWAI_DIR, MICKVVWAI_REPO, MICKVVWAI_BRANCH,
#   MICKVVWAI_PYTHON, HERMES_HOME, UV_BIN
#
# Requirements: Linux x86_64/aarch64, curl, git, ~2.5 GB free disk,
#   network to github.com, pypi.org and astral.sh. No root needed.
set -euo pipefail

REPO_DEFAULT="https://github.com/dududedaxiong/mickvvwai.git"
BRANCH_DEFAULT="main"
PYTHON_DEFAULT="3.14"
MIN_FREE_MB=2560

DIR="${MICKVVWAI_DIR:-$HOME/mickvvwai}"
REPO="${MICKVVWAI_REPO:-$REPO_DEFAULT}"
BRANCH="${MICKVVWAI_BRANCH:-$BRANCH_DEFAULT}"
PYTHON_VER="${MICKVVWAI_PYTHON:-$PYTHON_DEFAULT}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
UV_BIN="${UV_BIN:-}"
UPDATE=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: install-python.sh [--dir PATH] [--branch NAME] [--hermes-home PATH]
                         [--update] [--dry-run]

  --dir PATH         repo checkout directory (default: ~/mickvvwai)
  --branch NAME      git branch to check out (default: main)
  --hermes-home PATH runtime state directory (default: ~/.hermes)
  --update           if the checkout already exists, fast-forward it
                     (default: leave an existing checkout alone)
  --dry-run          print what would be done, change nothing

Env overrides: MICKVVWAI_DIR, MICKVVWAI_REPO, MICKVVWAI_BRANCH,
  MICKVVWAI_PYTHON, HERMES_HOME, UV_BIN
EOF
}

log()  { printf '[install-python] %s\n' "$*"; }
warn() { printf '[install-python] WARNING: %s\n' "$*" >&2; }
die()  { printf '[install-python] ERROR: %s\n' "$*" >&2; exit 1; }

# run: execute in normal mode, only echo in --dry-run mode.
run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dir)         [ $# -ge 2 ] || die "--dir needs a value"; DIR="$2"; shift 2 ;;
        --branch)      [ $# -ge 2 ] || die "--branch needs a value"; BRANCH="$2"; shift 2 ;;
        --hermes-home) [ $# -ge 2 ] || die "--hermes-home needs a value"; HERMES_HOME="$2"; shift 2 ;;
        --update)      UPDATE=1; shift ;;
        --dry-run)     DRY_RUN=1; shift ;;
        -h|--help)     usage; exit 0 ;;
        *)             die "unknown option: $1 (see --help)" ;;
    esac
done

VENV="$DIR/.venv"
VENV_PY="$VENV/bin/python"

# --- preflight (read-only; safe under --dry-run) ---------------------------
command -v curl >/dev/null 2>&1 || die "curl is required"
command -v git  >/dev/null 2>&1 || die "git is required"
FREE_MB="$(df --output=avail -m "$HOME" 2>/dev/null | tail -n 1 | tr -d ' ')"
case "$FREE_MB" in ''|*[!0-9]*) FREE_MB="" ;; esac  # df error text is not a number
if [ -n "$FREE_MB" ] && [ "$FREE_MB" -lt "$MIN_FREE_MB" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        warn "only ${FREE_MB} MB free under \$HOME, need >= ${MIN_FREE_MB} MB (dry-run continues)"
    else
        die "only ${FREE_MB} MB free under \$HOME, need >= ${MIN_FREE_MB} MB"
    fi
fi
log "target dir: $DIR (branch $BRANCH), HERMES_HOME: $HERMES_HOME"

# --- 1. uv -----------------------------------------------------------------
find_uv() {
    if [ -n "$UV_BIN" ] && [ -x "$UV_BIN" ]; then printf '%s' "$UV_BIN"; return 0; fi
    command -v uv 2>/dev/null && return 0
    for cand in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
        [ -x "$cand" ] && { printf '%s' "$cand"; return 0; }
    done
    return 1
}

if UV="$(find_uv)"; then
    log "uv found: $UV ($("$UV" --version 2>/dev/null || echo 'version unknown'))"
else
    log "uv not found — installing with the official installer (no root)..."
    # Official standalone installer, docs.astral.sh/uv/:
    #   curl -LsSf https://astral.sh/uv/install.sh | sh
    run sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
    if [ "$DRY_RUN" -eq 1 ]; then
        UV="uv"  # placeholder: dry-run installs nothing
    else
        UV="$(find_uv)" || die "uv install finished but no uv binary was found; add ~/.local/bin to PATH and re-run"
    fi
    log "uv installed: $UV"
fi
case ":$PATH:" in *":$(dirname "$UV"):"*) ;; *) export PATH="$(dirname "$UV"):$PATH" ;; esac

# --- 2. CPython 3.14 (standalone build; the repo lock covers 3.14 only) -----
log "fetching CPython $PYTHON_VER (uv python install)..."
run "$UV" python install "$PYTHON_VER"

# --- 3. repo checkout --------------------------------------------------------
if [ -d "$DIR/.git" ]; then
    ORIGIN="$(git -C "$DIR" remote get-url origin 2>/dev/null || true)"
    if [ "$ORIGIN" != "$REPO" ]; then
        die "$DIR is already a git checkout of a different remote ($ORIGIN); pick another --dir"
    fi
    CUR_BRANCH="$(git -C "$DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    [ "$CUR_BRANCH" = "$BRANCH" ] || warn "$DIR is on branch $CUR_BRANCH, requested $BRANCH — leaving it alone"
    if [ "$UPDATE" -eq 1 ]; then
        log "fast-forwarding existing checkout..."
        run git -C "$DIR" pull --ff-only
    else
        log "existing checkout kept as-is (re-run with --update to pull)"
    fi
elif [ -e "$DIR" ]; then
    die "$DIR exists and is not a git checkout; pick another --dir"
else
    log "cloning $REPO (branch $BRANCH)..."
    run git clone --branch "$BRANCH" --single-branch "$REPO" "$DIR"
fi

# --- 4. venv + locked deps ----------------------------------------------------
# `uv sync --frozen` honours uv.lock exactly (no re-resolution) and installs
# hermes-agent editable (setup.py's wheel guard does not apply to editable
# installs). The `messaging` extra carries python-telegram-bot, which the
# Telegram gateway needs; the `[all]` extra deliberately does NOT include it
# (upstream lazy-installs messaging backends at first use — here we want it
# up front so the gateway works right after install).
# UV_NO_CONFIG=1 keeps uv from picking up stray uv.toml/pyproject.toml
# files from the caller's home (same hygiene as scripts/install.sh).
log "syncing venv + locked deps (core + messaging extra)..."
run env UV_NO_CONFIG=1 "$UV" sync --frozen --python "$PYTHON_VER" --extra messaging --project "$DIR"

# --- 5. HERMES_HOME skeleton (never overwrite existing files) -----------------
log "seeding HERMES_HOME skeleton at $HERMES_HOME..."
run mkdir -p "$HERMES_HOME/logs" "$HERMES_HOME/plugins" "$HERMES_HOME/sessions"
if [ ! -e "$HERMES_HOME/.env" ]; then
    log "no $HERMES_HOME/.env yet — create it yourself (mode 600) with at least:"
    log "  TELEGRAM_BOT_TOKEN=<token from @BotFather>"
    log "  (model provider keys go there too; behaviour goes in config.yaml)"
fi

# --- 6. smoke checks (offline; no credentials needed) -------------------------
if [ "$DRY_RUN" -eq 1 ]; then
    log "dry-run done — nothing was changed."
    exit 0
fi
[ -x "$VENV_PY" ] || die "venv python missing at $VENV_PY — sync must have failed"
PY_VER="$("$VENV_PY" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
case "$PY_VER" in
    3.14.*) log "venv python: $PY_VER" ;;
    *) die "venv python is $PY_VER, expected 3.14.x" ;;
esac
"$VENV_PY" -c "import hermes_cli, hermes_constants, telegram; print('imports OK: hermes_cli + telegram')" \
    || die "import smoke check failed — re-run the installer"
[ -x "$VENV/bin/hermes" ] || warn "console script $VENV/bin/hermes missing (gateway still runs via python -m gateway.run)"

# --- summary ------------------------------------------------------------------
cat <<EOF

[install-python] done.
  repo:        $DIR (branch $BRANCH)
  venv:        $VENV  (python $PY_VER)
  HERMES_HOME: $HERMES_HOME

Next steps:
  1. Put your secrets in $HERMES_HOME/.env (mode 600):
       TELEGRAM_BOT_TOKEN=<token from @BotFather>
       <your model provider key, e.g. OPENROUTER_API_KEY / provider key>
     Or run the setup wizard:  $VENV/bin/hermes gateway setup
  2. Start the gateway:  $DIR/install/python/gateway-python.sh start
     (or: cd $DIR && HERMES_SITE=$DIR PYTHONPATH=$DIR $VENV/bin/python -m gateway.run)
  3. Talk to your bot in Telegram to verify it answers.
  4. One bot token = one running gateway. Stop any other gateway
     (cue / Altare / desktop) using the same Telegram bot first, or
     Telegram long-polling will fight between the two.

Update later:  bash install-python.sh --dir $DIR --update
  (re-syncs the venv from uv.lock; then restart the gateway)
EOF
