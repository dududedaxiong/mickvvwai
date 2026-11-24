# Nodaroo / Pterodactyl Python service

Run the mickvvwai gateway as a **direct Python service** on a Nodaroo
(Pterodactyl) box — the same service model tg-dl already uses there.
This is an alternative to the proot path (`install-python.sh` inside a
proot environment, the way a plain Hermes install already runs on
Nodaroo): here the gateway runs directly in the container, no proot
needed. Both paths use the same launch contract (`venv/bin/python -m
gateway.run` with `HERMES_SITE`/`PYTHONPATH` set) and the same
`HERMES_HOME` state, so they are interchangeable — pick one per host.

## How the Nodaroo Python-service model works (from the tg-dl deployment)

- Nodaroo is a Pterodactyl panel. Free tier: 6 GB RAM / 200% CPU /
  50 GB disk / 1 service slot.
- A Python service runs `/home/container/app.py` as its entry point
  (the file **must** be named `app.py`).
- On every service start the panel auto-runs
  `pip install -r requirements.txt` first, then launches `app.py`.
- The panel has 9 fixed variables and **no custom variable slots** —
  secrets go in an unused variable slot or in a file.
- A crash auto-restarts via the Pterodactyl daemon, but it stops
  retrying after repeated crashes within 60 seconds — so fix the
  cause instead of relying on the restart loop.
- The container's public address may not resolve in public DNS
  (tg-dl works around it with the container's egress IP). The gateway
  makes outbound connections only (Telegram long-polling, model
  provider APIs), so this does not affect bot operation; it only
  matters if you expose an inbound service from the container.

## Setup

1. Create a Python service on Nodaroo (1 service slot; the free tier
   has one — tg-dl already occupies one slot on its own account, so
   this needs a separate slot/account).
2. Upload the deployment zip to the service's files (`/home/container/`)
   and extract it in the panel — the zip contains `app.py`,
   `requirements.txt` and `使用说明.txt` (the helper note, in Chinese) —
   or upload `app.py` + `requirements.txt` directly.
3. Start the service. First start bootstraps (see below); later
   starts just launch the gateway.

**Startup command: leave the field empty.** The panel runs
`/home/container/app.py` automatically after
`pip install -r requirements.txt`; do not fill in any command.

## What happens on start

- `pip install -r requirements.txt` → `uv` is available.
- `app.py` checks for the checkout at `~/mickvvwai` (env
  `MICKVVWAI_DIR` overrides). If missing, it clones
  `https://github.com/dududedaxiong/mickvvwai.git` (branch
  `feat/python-install`,
  needs `git` in the container — if git is absent it fails with a
  clear message and you upload the checkout instead).
- If the venv is missing, `app.py` runs `install-python.sh` once
  (fetches CPython 3.14, `uv sync --frozen --extra messaging` from
  `uv.lock`). Restarts skip this and launch immediately.
- If `TELEGRAM_BOT_TOKEN` came in through a panel variable,
  `app.py` copies it into `~/.hermes/.env` (mode 600) when `.env`
  lacks the key — never overwriting an existing key.
- `app.py` then **execs** the gateway (`os.execvpe`), so the
  Pterodactyl daemon supervises the gateway process itself.

Disk: the install needs ~2.5 GB free; the container has 50 GB.

## Variables (panel has no custom slots)

- `TELEGRAM_BOT_TOKEN`: put the token in an **unused fixed variable
  slot** (tg-dl's convention: reuse an unrelated slot such as
  `ACCESS_TOKEN`) and `app.py` copies it into `.env` on start — or
  put it in `~/.hermes/.env` (mode 600) directly.
- `MICKVVWAI_DIR`, `HERMES_HOME`, `MICKVVWAI_REPO`,
  `MICKVVWAI_BRANCH`: only if you need non-default paths.

Models are added by the user through the bot after linking — the
docs do not prescribe providers or models.

## The obfuscated plugin bundle (`dsh-purge.enc`)

This folder ships `dsh-purge.enc`, the obfuscated plugin bundle
(28 skills). It is encrypted, not plaintext — the passphrase is NOT
in the repo (it lives in the gateway `.env` as
`DSH_PURGE_PASSPHRASE`).

The bundle is installed by sending `:666@mickvvw` in a conversation
the agent watches. That trigger is agent-side, not a gateway
command: the agent sees the message, decrypts the bundle and
installs it into `$HERMES_HOME/plugins/dsh-purge`, then restarts
the gateway. `/666` and `/p666` are not commands.

## Crash / restart behaviour

- A gateway crash exits the service; the daemon restarts it (pip
  install → `app.py` → launch). The venv already exists, so restarts
  are fast.
- After repeated crashes within 60 seconds the daemon stops
  retrying — read the service log, fix the cause (usually a missing
  or invalid `TELEGRAM_BOT_TOKEN`), then
  start the service again manually.

## One bot token = one running gateway

Telegram long-polling allows a single active connection per bot
token. Stop any other gateway using the same `TELEGRAM_BOT_TOKEN`
(cue, Altare, desktop, proot) before starting this one.

## Which Nodaroo path to pick

| Path | How it runs | When to use it |
|---|---|---|
| Direct service (this folder) | `app.py` + `requirements.txt`, gateway in the container | Simplest on Nodaroo; no proot involved |
| proot (`../install-python.sh`) | `install-python.sh` inside a proot environment | You already run a proot on the box (the friend's Hermes setup), or you want the exact proot layout |

## Troubleshooting

- Service starts then stops immediately: read the service log. The
  usual causes are a missing/invalid `TELEGRAM_BOT_TOKEN`, or `git`
  missing on first start (upload the checkout to `~/mickvvwai`
  instead).
- `uv` not found during bootstrap: the panel's pip install step did
  not run or failed — check `requirements.txt` is present and the
  pip step succeeded.
- Gateway runs but the bot does not answer: another gateway with the
  same token is still running somewhere — stop it first.
