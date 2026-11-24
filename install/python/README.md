# Python install (proot / Nodaroo / plain Linux)

An **additional** install method for the mickvvwai gateway. The existing
methods stay exactly as they are — this one is for hosts where the
desktop app and Docker are not available or not wanted, e.g. a proot
environment on a Nodaroo / Pterodactyl box (the way a plain Hermes
install already runs there).

| Method | Where it runs | How the gateway starts |
|---|---|---|
| Desktop AppImage / app bundle | Desktop Linux | App spawns the gateway detached |
| Docker image (`mickvvwai:altare`) | Any Docker host / Altare | `docker compose up`, `gateway run` in-container |
| Upstream `scripts/install.sh` | Full Linux host | PM-managed source install |
| **Python install (this folder)** | **proot / Nodaroo / plain Linux, no root** | **`uv sync` venv + `python -m gateway.run`** |

The launch contract is identical to the desktop-payload gateway
(`venv/bin/python -m gateway.run` with `HERMES_SITE`/`PYTHONPATH` set
to the checkout); only the venv provenance differs (uv-built here,
desktop-built there). Runtime state lives in `HERMES_HOME`
(`~/.hermes` by default) in all methods, so config, sessions and
plugins carry over unchanged.

## Requirements

- Linux x86_64 or aarch64 (proot is fine; no root needed)
- `curl`, `git`
- ~2.5 GB free disk
- Network to `github.com`, `pypi.org` and `astral.sh`
- Nothing else — uv and CPython are fetched by the installer

## Install

```bash
# from a clone of this repo, or fetch the script standalone:
bash install/python/install-python.sh
```

What it does: installs uv (official installer) if missing, fetches
standalone CPython 3.14 (the only version the repo lock covers),
clones `https://github.com/dududedaxiong/mickvvwai.git` (branch `main`)
to `~/mickvvwai`, creates `.venv` with `uv sync --frozen --extra
messaging` (hermes-agent editable + locked deps; the `messaging` extra
carries `python-telegram-bot`, which the Telegram gateway needs), seeds
an empty `~/.hermes` skeleton, and runs offline smoke checks
(`hermes_cli` + `telegram` imports).

Options: `--dir PATH` (checkout dir), `--branch NAME`,
`--hermes-home PATH`, `--update` (fast-forward an existing checkout),
`--dry-run` (print the plan, change nothing). Env overrides:
`MICKVVWAI_DIR`, `MICKVVWAI_REPO`, `MICKVVWAI_BRANCH`,
`MICKVVWAI_PYTHON`, `HERMES_HOME`, `UV_BIN`.

Re-running the script is safe (idempotent): it skips what is already
in place and re-syncs the venv from `uv.lock`.

## Configure

The installer writes **no secrets**. Before the first start, put them
in `~/.hermes/.env` (mode `600`):

```bash
TELEGRAM_BOT_TOKEN=<token from @BotFather>
# plus your model provider key(s), e.g. OPENROUTER_API_KEY=<key>
# (behaviour goes in ~/.hermes/config.yaml, not in .env)
```

Or run the interactive wizard instead:

```bash
~/mickvvwai/.venv/bin/hermes gateway setup
```

To reuse an existing install's state (cue / desktop), copy that
`~/.hermes` directory over — `config.yaml`, `.env`, `sessions/`,
`plugins/` — instead of configuring from scratch.

## Start / stop

```bash
install/python/gateway-python.sh start    # nohup + pidfile, log: ~/.hermes/logs/gateway.out
install/python/gateway-python.sh status
install/python/gateway-python.sh logs     # last 100 lines; logs 200 for more
install/python/gateway-python.sh restart
install/python/gateway-python.sh stop
```

On a host with systemd user sessions, the optional unit in
`mickvvwai-gateway-python.service` can replace the script (see the
header comment inside it). Equivalent manual start:

```bash
cd ~/mickvvwai
HERMES_SITE=~/mickvvwai PYTHONPATH=~/mickvvwai ~/mickvvwai/.venv/bin/python -m gateway.run
```

## Update

```bash
bash install/python/install-python.sh --dir ~/mickvvwai --update
install/python/gateway-python.sh restart
```

This fast-forwards the checkout and re-syncs the venv from `uv.lock`.

## Nodaroo / Pterodactyl

On a Nodaroo box there are two ways to run the gateway, both using
the same launch contract and the same `HERMES_HOME` state:

- **Direct Python service** (`nodaroo/` in this folder): upload
  `nodaroo/app.py` + `nodaroo/requirements.txt` as the service files.
  The panel auto-runs `pip install -r requirements.txt` (only carries
  `uv`), then `app.py` clones the repo and runs the installer on
  first start, and execs the gateway on every start. See
  `nodaroo/README.md` for the service model (entry point must be
  `app.py`, 9 fixed variables with no custom slots, crash auto-restart
  behaviour, DNS/egress-IP note).
- **proot** (this page): run `install-python.sh` inside a proot
  environment on the box — the way a plain Hermes install already
  runs on Nodaroo.

Pick one per host. Either way, one bot token = one running gateway.

## :666 / dsh-purge — unchanged

The `:666@mickvvw` flow works exactly as on the other installs: it is
agent-side (the agent decrypts the bundle and installs it into
`$HERMES_HOME/plugins/dsh-purge`), so the install method does not
matter. The bundle file and passphrase live where they always did;
this install only guarantees the `plugins/` directory exists for the
install to land in. `/666` and `/p666` are not commands (they answer
`Unknown command`); the trigger is `:666@mickvvw`.

## One bot token = one running gateway

Telegram long-polling allows a single active connection per bot token.
Stop any other gateway using the same `TELEGRAM_BOT_TOKEN` (cue,
Altare, desktop) before starting this one, or the two will fight over
updates and messages will be missed or duplicated.

## What this install does not include

- No Chromium / browser tool binaries (the Docker image stages a
  pinned Chromium; here the browser tool is unavailable until PM
  installs it on demand via `hermes pm install agent-browser`).
- No desktop app, dashboard auto-start, or s6 supervision — the
  gateway is a plain `nohup` process (or the systemd unit above).
- No pinned system SQLite: the Docker image builds a fixed SQLite
  (WAL-reset bug); here the gateway uses the host Python's `sqlite3`
  against the system libsqlite3. If the host SQLite is older than
  3.51.3, watch the logs for WAL-related warnings — the gateway's
  SQLite layer carries mitigations, but the fully fixed path remains
  the Docker image.

## Troubleshooting

- `uv: command not found` after install: add `~/.local/bin` to `PATH`
  (`export PATH="$HOME/.local/bin:$PATH"`) and re-run.
- `uv sync` fails on resolution: check the checkout is on a branch
  whose `uv.lock` matches `pyproject.toml` (`main` is the tested one),
  and that Python is 3.14.x (`~/mickvvwai/.venv/bin/python --version`).
- `ModuleNotFoundError: telegram` at start: the `messaging` extra did
  not install — re-run the installer (it re-syncs with the extra).
- Gateway starts then exits: read `~/.hermes/logs/gateway.out`;
  the usual causes are a missing/invalid `TELEGRAM_BOT_TOKEN` or no
  model provider key.
- `hermes` entry point re-syncs on first launch: `hermes_bootstrap`
  activates the PM environment on import; the first run may take a
  while and needs network. Later runs reuse the synced venv.

## Uninstall

```bash
install/python/gateway-python.sh stop
rm -rf ~/mickvvwai ~/.hermes
# also remove uv if nothing else uses it: rm -rf ~/.local/bin/uv ~/.local/share/uv
```

## Security notes

- No secret, token or key is stored in this repo or in these scripts.
  `.env` is secrets-only and should stay mode `600`; never paste its
  contents into chat, issues or logs.
- The installer only fetches from `github.com/dududedaxiong/mickvvwai`,
  `astral.sh` (uv installer) and PyPI (via uv).
