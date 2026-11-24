#!/usr/bin/env python3
"""Nodaroo / Pterodactyl Python-service entry point for the mickvvwai gateway.

The panel runs this file as /home/container/app.py and auto-runs
`pip install -r requirements.txt` first (which provides `uv`).

Flow on every service start:
  1. If the repo checkout is missing, clone it (needs `git` in the
     container; if git is absent this fails with a clear message and
     you upload the checkout instead).
  2. If the venv is missing, run install-python.sh once (uv sync from
     uv.lock — the gateway's real deps; requirements.txt only carries
     `uv` itself).
  3. If TELEGRAM_BOT_TOKEN came in through a panel variable, copy it
     into $HERMES_HOME/.env (mode 600) when .env lacks it — the
     gateway reads .env, and the panel has no custom variable slots.
  4. exec the gateway (os.execvpe replaces this process, so the
     Pterodactyl daemon supervises the gateway itself; a crash exits
     the service and the daemon auto-restarts it).

Stdlib only — nothing here needs the gateway's dependencies.

Env overrides: MICKVVWAI_DIR (default ~/mickvvwai, i.e.
  /home/container/mickvvwai on Nodaroo), HERMES_HOME (default
  ~/.hermes), MICKVVWAI_REPO, MICKVVWAI_BRANCH, TELEGRAM_BOT_TOKEN.
  MICKVVWAI_GIT_TOKEN: a fine-grained personal access token with
  read-only contents access to the repo, used only to build the clone
  URL when the repo is private (see DEPLOY.md). It is never logged
  or written to any file. If the clone fails without it, this script
  dies with a clear message instead of a bare git traceback; the
  fallback is to upload the repo checkout manually.
"""
import os
import shutil
import subprocess
import sys

REPO_DEFAULT = "https://github.com/dududedaxiong/mickvvwai.git"
# The install files live on this branch until it is merged to main;
# switch back to "main" after the merge.
BRANCH_DEFAULT = "feat/python-install"


def log(msg):
    print("[nodaroo-app] %s" % msg, flush=True)


def die(msg):
    print("[nodaroo-app] ERROR: %s" % msg, file=sys.stderr, flush=True)
    sys.exit(1)


def _clone_url(repo, token):
    """Build the clone URL. The token is only used for the clone URL
    and is never logged. Only GitHub HTTPS URLs get the token; any
    other repo URL is used as-is."""
    if token and repo.startswith("https://github.com/"):
        return "https://" + token + "@" + repo[len("https://"):]
    return repo


def _scrub(text, token):
    """Remove the token from text before it is printed, so a failed
    clone can never leak it into the service log."""
    return text.replace(token, "<redacted>") if token else text


def main():
    home = os.path.expanduser("~")  # /home/container on Nodaroo
    checkout = os.environ.get("MICKVVWAI_DIR", os.path.join(home, "mickvvwai"))
    hermes_home = os.environ.get("HERMES_HOME", os.path.join(home, ".hermes"))
    repo = os.environ.get("MICKVVWAI_REPO", REPO_DEFAULT)
    branch = os.environ.get("MICKVVWAI_BRANCH", BRANCH_DEFAULT)
    git_token = os.environ.get("MICKVVWAI_GIT_TOKEN", "").strip()
    venv_py = os.path.join(checkout, ".venv", "bin", "python")
    installer = os.path.join(checkout, "install", "python", "install-python.sh")

    # 1. checkout ------------------------------------------------------------
    if not os.path.isdir(os.path.join(checkout, ".git")):
        if not shutil.which("git"):
            die(
                "git not found and no checkout at %s — upload the repo "
                "checkout there, or use a container image with git" % checkout
            )
        clone_url = _clone_url(repo, git_token)
        # Log the public URL only — never the token-bearing one.
        log("cloning %s (branch %s) into %s ..." % (repo, branch, checkout))
        try:
            subprocess.run(
                ["git", "clone", "--branch", branch, "--single-branch",
                 clone_url, checkout],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            err = _scrub(
                (e.stderr or "") + (e.stdout or ""), git_token
            ).strip()
            if err:
                print(err, file=sys.stderr, flush=True)
            die(
                "git clone failed (exit %d). If this repo is private, the "
                "public clone URL cannot work: set MICKVVWAI_GIT_TOKEN to "
                "a fine-grained personal access token with read-only "
                "contents access to this repo (put it in an unused panel "
                "variable slot, or in the environment), or upload the repo "
                "checkout to %s manually and restart the service."
                % (e.returncode, checkout)
            )

    # 2. venv ------------------------------------------------------------------
    if not (os.path.isfile(venv_py) and os.access(venv_py, os.X_OK)):
        if not os.path.isfile(installer):
            die("installer missing at %s — checkout looks incomplete" % installer)
        log("venv missing — running install-python.sh (one-time setup) ...")
        subprocess.run(["bash", installer, "--dir", checkout], check=True)

    # 3. panel-provided bot token -> .env ---------------------------------------
    # The panel has fixed variable slots and no custom ones; tg-dl's
    # convention is to put the secret in an unused slot. The gateway
    # reads $HERMES_HOME/.env, so copy the variable in when .env
    # doesn't already carry the key. Never overwrite an existing key.
    os.makedirs(os.path.join(hermes_home, "logs"), exist_ok=True)
    os.makedirs(os.path.join(hermes_home, "plugins"), exist_ok=True)
    os.makedirs(os.path.join(hermes_home, "sessions"), exist_ok=True)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    env_path = os.path.join(hermes_home, ".env")
    if token:
        existing = ""
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
        if "TELEGRAM_BOT_TOKEN" not in existing:
            with open(env_path, "a", encoding="utf-8") as f:
                f.write("TELEGRAM_BOT_TOKEN=%s\n" % token)
            os.chmod(env_path, 0o600)
            log("TELEGRAM_BOT_TOKEN from panel variable written to .env")
    elif not os.path.exists(env_path):
        log(
            "no TELEGRAM_BOT_TOKEN in environment and no .env yet — "
            "put the token in an unused panel variable slot or in "
            "%s (mode 600)" % env_path
        )

    # 4. launch ------------------------------------------------------------------
    # exec: this process BECOMES the gateway, so the Pterodactyl daemon
    # supervises it directly and a crash restarts the service.
    os.chdir(checkout)
    env = dict(os.environ)
    env.update(
        {
            "HERMES_HOME": hermes_home,
            "HERMES_SITE": checkout,
            "PYTHONPATH": checkout,
        }
    )
    log("starting gateway (checkout %s, HERMES_HOME %s) ..." % (checkout, hermes_home))
    os.execvpe(venv_py, [venv_py, "-m", "gateway.run"], env)


if __name__ == "__main__":
    main()
