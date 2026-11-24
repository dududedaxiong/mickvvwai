# mickvvwai deployment plan

How to run the mickvvwai gateway, which method to pick, and what to do
when the repo is private. This is an additive document — it does not
replace the per-method READMEs under `install/python/`.

## Methods at a glance

| # | Method | Where it runs | How the gateway starts | Best for |
|---|--------|---------------|------------------------|----------|
| 1 | Desktop app | Desktop Linux (AppImage / app bundle) | App spawns the gateway detached | Day-to-day use on a desktop |
| 2 | Docker (`mickvvwai:altare`) | Any Docker host / Altare | `docker compose up`, `gateway run` in-container | Always-on hosted gateway; the fully pinned path (Chromium, fixed SQLite) |
| 3 | Python install (proot) | proot / plain Linux, no root | `install/python/gateway-python.sh start` | Hosts without Docker or a desktop (e.g. a Nodaroo proot) |
| 4 | Nodaroo direct service | Nodaroo / Pterodactyl Python service | Panel starts `app.py`, which execs the gateway | Simplest on Nodaroo; no proot involved |

All four share the same launch contract (`venv/bin/python -m
gateway.run` with `HERMES_SITE`/`PYTHONPATH` set to the checkout)
and the same runtime state in `HERMES_HOME` (`~/.hermes` by
default), so config, sessions and plugins carry over between methods.
Adding a method never changes the others.

## Choosing

- Desktop available → method 1.
- Hosted, always-on, want the fully pinned environment → method 2.
- No Docker, no desktop, plain Linux or proot → method 3 (see
  `install/python/README.md`).
- Nodaroo box → method 4 (see `install/python/nodaroo/README.md`),
  or method 3 inside a proot if one is already running there.
  Pick one per host.

## One bot token = one running gateway

Telegram long-polling allows a single active connection per bot token.
Before starting a gateway anywhere, stop every other gateway using
the same `TELEGRAM_BOT_TOKEN` (cue, Altare, desktop, proot,
Nodaroo). Two gateways on one token fight over updates; messages get
missed or duplicated.

## Secrets

The only secret the install needs is `TELEGRAM_BOT_TOKEN`, which lives
in `$HERMES_HOME/.env` (mode `600`). Behaviour goes in
`$HERMES_HOME/config.yaml`, never in `.env`. No secret is stored in
this repo or in any install script — never paste `.env` contents
into chat, issues or logs.

Models are added by the user through the bot after linking — the
docs do not prescribe providers or models, and no provider or model
configuration belongs here.

## :666 / dsh-purge — how the trigger works

`:666@mickvvw` is the trigger that installs the Xiaomajiang
(dsh-purge) plugin, including its 28 skills. It is agent-side, not a
gateway command:

- Send `:666@mickvvw` (exact text, with the `@mickvvw` suffix) as a
  normal message in the conversation with the bot.
- The agent sees it, decrypts the bundle and installs it into
  `$HERMES_HOME/plugins/dsh-purge`, then restarts the gateway.
- The AI does **not** reply to that message — it just performs the
  installation.
- `/666` and `/p666` are not commands (they answer `Unknown
  command`).

The install method does not matter: the bundle file and passphrase
live where they always did, and every method provides the `plugins/`
directory for the install to land in.

## Nodaroo direct service (method 4) in detail

Modelled on the tg-dl deployment on the same panel.

- Panel: Nodaroo is a Pterodactyl panel. Free tier: 6 GB RAM /
  200% CPU / 50 GB disk / **1 service slot** (tg-dl already occupies
  one slot on its own account, so this needs a separate slot or
  account).
- Service type: Python. The entry point **must** be named `app.py`
  and live at `/home/container/app.py`.
- Upload: `install/python/nodaroo/app.py` +
  `install/python/nodaroo/requirements.txt` (only carries `uv`).
- Start sequence: the panel auto-runs `pip install -r
  requirements.txt`, then `app.py`. First start clones the repo and
  runs the installer (fetches CPython 3.14, `uv sync` from `uv.lock`,
  ~2.5 GB free disk needed); later starts launch the gateway
  directly. `app.py` execs the gateway, so the Pterodactyl daemon
  supervises it.
- Variables: the panel has 9 fixed variable slots and **no custom
  slots**. Put `TELEGRAM_BOT_TOKEN` in an unused slot (tg-dl's
  convention: reuse an unrelated slot such as `ACCESS_TOKEN`);
  `app.py` copies it into `$HERMES_HOME/.env` (mode 600) on start,
  never overwriting an existing key.
- Crash/restart: a gateway crash exits the service and the daemon
  auto-restarts it (restarts are fast — the venv already exists).
  After repeated crashes within 60 seconds the daemon stops
  retrying: read the service log, fix the cause (usually a missing
  or invalid `TELEGRAM_BOT_TOKEN`), then
  start the service manually.
- Network: the container's public address may not resolve in public
  DNS (tg-dl works around it with the container's egress IP). The
  gateway only makes outbound connections (Telegram long-polling,
  model provider APIs), so this does not affect bot operation.

## Private repo

This repo is private. A plain `git clone
https://github.com/dududedaxiong/mickvvwai.git` fails without
credentials. For any fresh deploy that clones the repo:

- **Option A — read token (recommended):** create a fine-grained
  personal access token with read-only access to this repo's contents
  (no other permissions), and set it as `MICKVVWAI_GIT_TOKEN` in the
  environment before the clone runs. On Nodaroo, put it in an unused
  panel variable slot the same way as the bot token (see above);
  `install/python/nodaroo/app.py` uses it only to build the clone
  URL and never prints or stores it. The token value must never be
  committed, pasted into chat, or written into any repo file.
- **Option B — manual checkout:** clone the repo on a machine that
  has access and upload the checkout to the deploy host
  (`~/mickvvwai` on Nodaroo, or the `--dir` path for
  `install-python.sh`). If a `.git` directory already exists there,
  the installer/clone step is skipped, so a wrong or partial checkout
  must be deleted first.
- If a clone fails, `app.py` exits with a clear message pointing at
  these two options instead of a bare git traceback.

## Updating

- Python/proot: re-run `install-python.sh --update`, then restart
  the gateway.
- Nodaroo: restart the service (the venv already exists, so the
  restart is fast); for a repo update, re-run the installer or
  re-clone as in the private-repo section above.
- Docker: pull the new image and recreate the container.
- Desktop: reinstall the new bundle.

## Files

- `install/python/install-python.sh` — Python installer
- `install/python/gateway-python.sh` — start/stop/status/logs
- `install/python/mickvvwai-gateway-python.service` — optional
  systemd user unit
- `install/python/README.md` — Python install details
- `install/python/nodaroo/app.py` — Nodaroo entry point
- `install/python/nodaroo/requirements.txt` — Nodaroo deps (`uv`)
- `install/python/nodaroo/README.md` — Nodaroo service model
- `install/python/DEPLOY.md` — this document
