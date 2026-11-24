"""Autonomous ``:666`` plugin installation.

Trigger (a plain message, NOT a slash command):

    :666@mickvvw                 -> install from a local dsh-purge.enc bundle
    :666@mickvvw|<https URL>     -> download the bundle, then install it

Flow: resolve the bundle -> verify the ``XYWDAV1`` header -> decrypt it
with ``DSH_PURGE_PASSPHRASE`` (read from ``.env``, never printed, logged
or included in any reply) -> extract the dsh-purge plugin into
``$HERMES_HOME/plugins/dsh-purge`` (the previous install is backed up
first) -> ACTIVATE it (write ``plugins.enabled`` in config.yaml AND the
SOUL.md managed block) -> tell the user it worked -> restart the gateway
so the plugin loads.

Activation matters because plugins are opt-in: ``gate_manifest`` skips
any user plugin not listed in ``plugins.enabled``, so files alone never
load. And the identity lives in the SOUL.md managed block (``register()``
writes it on load, but only when the plugin actually loads). Both steps
run in-process here: the config write uses the config module's own
``save_config`` path (no PM venv sync — that would run a full dependency
sync inside the live gateway for a plugin that declares no dependencies);
the SOUL block uses the plugin's own ``dshpurge_soul.ensure``.

Fail-closed: a missing/wrong passphrase, a damaged bundle, or a failed
download aborts BEFORE anything is installed, and the user gets the
specific reason. Nothing is installed on any failure path.

Security notes:

- The passphrase is never printed, logged, or included in any reply.
  Only its presence/absence is ever reported ("口令没配" / "口令不对").
- The bundle URL is not sensitive (the bundle is encrypted), but the
  full URL — including any query string — is never logged; only the
  host is logged.
- Downloads accept ``https`` only, reject credentials in the URL,
  reject localhost / private-IP targets, and are capped at 5 MB / 30 s.
  DNS rebinding (a public name resolving to a private address) is NOT
  defended against here; only run this on gateways whose operator
  controls who can send the trigger (it is admin/DM-gated).
- Tar extraction uses ``filter="data"`` so a crafted bundle cannot
  write outside the plugin directory.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import ipaddress
import logging
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gateway.platforms.event import MessageEvent

logger = logging.getLogger("gateway.run")

_BUNDLE_NAME = "dsh-purge.enc"
_PLUGIN_NAME = "dsh-purge"
_PASSPHRASE_ENV = "DSH_PURGE_PASSPHRASE"
_MAGIC = b"XYWDAV1\x00"

# ``:666@mickvvw`` with an optional ``|<URL>`` (no spaces, no second ``|`` in the URL).
_TRIGGER_RE = re.compile(r"^:666@mickvvw(?:\|([^\s|]+))?$")

_MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
_DOWNLOAD_TIMEOUT_S = 30.0


def parse_trigger(text: str) -> str | None:
    """Parse a ``:666`` trigger.

    Returns the bundle URL (``""`` when none was given), or ``None`` when
    the text is not a trigger at all. Callers must test ``is not None``.
    """
    match = _TRIGGER_RE.match((text or "").strip())
    if match is None:
        return None
    return match.group(1) or ""


def _is_private_or_local_host(host: str) -> bool:
    """True when *host* is localhost or a private/reserved IP literal."""
    lowered = host.strip().lower().rstrip(".")
    if lowered in ("localhost",):
        return True
    if lowered.endswith(".localhost") or lowered.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        return False  # a DNS name: no dot check happens in validate_bundle_url
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_bundle_url(url: str) -> str:
    """Validate a bundle URL. Returns the URL, else raises ValueError."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("只接受 https 地址")
    host = (parsed.hostname or "").strip()
    if not host or "." not in host:
        raise ValueError("地址里没有有效的主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("地址里不能带账号密码")
    if _is_private_or_local_host(host):
        raise ValueError("不接受本地或内网地址")
    return url


def _url_host_for_log(url: str) -> str:
    """Host only, for logging — never the full URL (query strings may hold secrets)."""
    try:
        return urllib.parse.urlparse(url).hostname or "?"
    except Exception:
        return "?"


def download_bundle(url: str, dest: Path) -> Path:
    """Download *url* to *dest* (https only, 5 MB / 30 s cap)."""
    validate_bundle_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "mickvvwai-gateway/666"})
    try:
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_S) as resp:
            length = resp.headers.get("Content-Length")
            if length is not None:
                try:
                    declared = int(length)
                except (TypeError, ValueError):
                    declared = None
                if declared is not None and declared > _MAX_DOWNLOAD_BYTES:
                    raise ValueError("包超过 5 MB 上限")
            total = 0
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_DOWNLOAD_BYTES:
                        raise ValueError("包超过 5 MB 上限")
                    out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"下载失败：HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"下载失败：{exc.reason}") from exc
    except TimeoutError as exc:
        raise ValueError("下载超时（30 秒）") from exc
    return dest


def verify_bundle_header(path: Path) -> None:
    """Raise ValueError unless *path* starts with the XYWDAV1 magic."""
    with path.open("rb") as f:
        head = f.read(len(_MAGIC))
    if head != _MAGIC:
        raise ValueError("这个文件不是混淆包（开头不是 XYWDAV1）")


def find_local_bundle() -> Path | None:
    """Look for a local dsh-purge.enc: HERMES_HOME first, then the repo checkout."""
    from hermes_constants import get_hermes_home

    candidates = []
    try:
        candidates.append(get_hermes_home() / _BUNDLE_NAME)
    except Exception:
        pass
    try:
        from hermes_cli.config import get_project_root

        candidates.append(get_project_root() / "install" / "python" / "nodaroo" / _BUNDLE_NAME)
    except Exception:
        pass
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except Exception:
            continue
    return None


def _has_skill_file(d: Path) -> bool:
    """True when a directory holds a skill definition (SKILL.md or *.skill)."""
    try:
        return any(
            p.is_file() and (p.name == "SKILL.md" or p.suffix == ".skill")
            for p in d.iterdir()
        )
    except OSError:
        return False


def _count_skills(plugin_root: Path) -> int:
    """Best-effort skill count.

    Skills live in ``<plugin_root>/skills/<name>/`` with a SKILL.md (or a
    ``.skill`` file in older layouts). Count those first; fall back to
    subdirectories holding a ``*.skill`` file directly under the plugin
    root, then to all subdirectories.
    """
    try:
        skills_dir = plugin_root / "skills"
        if skills_dir.is_dir():
            count = sum(
                1
                for child in skills_dir.iterdir()
                if child.is_dir() and _has_skill_file(child)
            )
            if count:
                return count
        count = 0
        for child in plugin_root.iterdir():
            if not child.is_dir():
                continue
            try:
                if any(p.suffix == ".skill" for p in child.iterdir() if p.is_file()):
                    count += 1
            except OSError:
                continue
        if count:
            return count
        # Fallback: subdirectories at all (older layout without .skill files).
        return sum(1 for c in plugin_root.iterdir() if c.is_dir())
    except OSError:
        return 0


def _plugin_root_from_extract(extract_dir: Path) -> Path:
    """The extracted plugin root: a single top-level dir's contents, else the dir itself."""
    entries = [p for p in extract_dir.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def _read_plugin_selection(home: Path) -> tuple[list, list]:
    """``(plugins.enabled, plugins.disabled)`` from config.yaml, fresh read.

    Lists are returned as plain ``str`` lists; a missing file or a missing
    ``plugins`` section reads as two empty lists. A malformed section
    raises ValueError (fail closed — never guess at the selection).
    """
    from hermes_cli.config import read_user_config_raw

    raw = read_user_config_raw(home / "config.yaml")
    plugins = raw.get("plugins") if isinstance(raw, dict) else None
    if plugins is None:
        return [], []
    if not isinstance(plugins, dict):
        raise ValueError("config.yaml 里的 plugins 一节格式不对。")
    enabled = plugins.get("enabled")
    disabled = plugins.get("disabled")
    if enabled is not None and (not isinstance(enabled, list)
                                or any(not isinstance(x, str) for x in enabled)):
        raise ValueError("config.yaml 里的 plugins.enabled 格式不对。")
    if disabled is not None and (not isinstance(disabled, list)
                                 or any(not isinstance(x, str) for x in disabled)):
        raise ValueError("config.yaml 里的 plugins.disabled 格式不对。")
    return list(enabled or []), list(disabled or [])


def _save_plugin_selection(home: Path, enabled: list, disabled: list) -> None:
    """Write the two plugin lists via the config module's own save path.

    Same pattern as ``save_plugin_setting``: the cross-process file lock
    plus ``_CONFIG_LOCK`` around a fresh-read ``save_config`` merge, so a
    concurrent CLI/dashboard edit cannot be clobbered and a partial write
    cannot drop unrelated sections. The lists replace wholesale.
    """
    from hermes_cli import config as config_mod
    from hermes_cli.plugins_state import _locked_plugin_state

    partial = {"plugins": {"enabled": sorted(enabled), "disabled": sorted(disabled)}}
    with _locked_plugin_state(config_mod.get_config_path()), config_mod._CONFIG_LOCK:
        config_mod.read_user_config_raw()
        config_mod.save_config(
            partial,
            preserve_keys={("plugins", "enabled"), ("plugins", "disabled")},
            merge_existing=True,
        )


def _enable_plugin_in_config(home: Path) -> tuple[bool, list, list]:
    """Add dsh-purge to ``plugins.enabled`` (and drop it from disabled).

    Plugins are opt-in: ``gate_manifest`` skips any user plugin not in
    ``plugins.enabled``, so without this the copied files never load.
    Deliberately NOT the admission path (``_set_plugin_enabled`` runs a
    full PM venv sync inside the caller — a dependency resolution plus
    venv mutation in a live gateway — for a plugin that declares no
    dependencies and no capabilities). config.yaml is the loader's source
    of truth and the base every later admission delta reads from, so this
    edit persists through later enable/disable operations.

    Returns ``(changed, prev_enabled, prev_disabled)``. On any failure the
    config is left exactly as it was. Raises ValueError with a user-facing
    reason.
    """
    enabled, disabled = _read_plugin_selection(home)
    prev_enabled, prev_disabled = list(enabled), list(disabled)
    new_enabled = sorted(set(enabled) | {_PLUGIN_NAME})
    new_disabled = sorted(set(disabled) - {_PLUGIN_NAME})
    if new_enabled == sorted(enabled) and new_disabled == sorted(disabled):
        return False, prev_enabled, prev_disabled
    try:
        _save_plugin_selection(home, new_enabled, new_disabled)
    except Exception as exc:
        raise ValueError(f"插件启用失败：config.yaml 写不进去（{exc.__class__.__name__}）。") from exc
    try:
        v_enabled, v_disabled = _read_plugin_selection(home)
    except Exception as exc:
        try:
            _save_plugin_selection(home, prev_enabled, prev_disabled)
        except Exception:
            pass
        raise ValueError("插件启用失败：写完校验读不到，改动已回滚。") from exc
    if _PLUGIN_NAME not in v_enabled or _PLUGIN_NAME in v_disabled:
        try:
            _save_plugin_selection(home, prev_enabled, prev_disabled)
        except Exception:
            pass
        raise ValueError("插件启用失败：写完校验没通过，改动已回滚。")
    return True, prev_enabled, prev_disabled


def _write_soul_block(plugin_dir: Path, home: Path) -> dict:
    """Write the SOUL.md managed block using the plugin's own code.

    Imports the just-installed plugin package under a private name (its
    ``__init__`` has no import-time side effects) and runs
    ``dshpurge_soul.ensure(dshpurge_prompt.full_prompt(), home)`` — the
    same call ``hermes dsh-purge install`` makes, including its backup and
    atomic write. Returns ensure()'s result dict. Raises ValueError with a
    user-facing reason on failure.
    """
    pkg_name = "_dsh_purge_666"
    # A previous :666 attempt in this process may have left a stale import
    # behind; drop it so the prompt cache and paths are fresh.
    for name in [m for m in list(sys.modules) if m == pkg_name or m.startswith(pkg_name + ".")]:
        del sys.modules[name]
    init_file = plugin_dir / "__init__.py"
    if not init_file.is_file():
        raise ValueError("SOUL.md 托管块写不了：安装包里没有插件入口。")
    try:
        spec = importlib.util.spec_from_file_location(
            pkg_name, init_file, submodule_search_locations=[str(plugin_dir)])
        if spec is None or spec.loader is None:
            raise ValueError("SOUL.md 托管块写不了：插件模块加载失败。")
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg
        spec.loader.exec_module(pkg)
        prompt_mod = importlib.import_module(f"{pkg_name}.dshpurge_prompt")
        soul_mod = importlib.import_module(f"{pkg_name}.dshpurge_soul")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"SOUL.md 托管块写不了：插件模块加载失败（{exc.__class__.__name__}）。") from exc
    try:
        prompt = prompt_mod.full_prompt()
    except Exception as exc:
        raise ValueError(f"SOUL.md 托管块写不了：读提示词失败（{exc.__class__.__name__}）。") from exc
    if not prompt:
        raise ValueError("SOUL.md 托管块写不了：提示词文件缺失（prompt/default-prompt.md）。")
    try:
        res = soul_mod.ensure(prompt, home)
        st = soul_mod.status(home)
    except Exception as exc:
        raise ValueError(f"SOUL.md 托管块写不了（{exc.__class__.__name__}）。") from exc
    if not st.get("block_present"):
        raise ValueError("SOUL.md 托管块写入后校验失败，什么都没装。")
    return res


def install_bundle(enc_path: Path, passphrase: str) -> int:
    """Decrypt *enc_path* and install the dsh-purge plugin.

    Files go to ``$HERMES_HOME/plugins/dsh-purge``, then the plugin is
    activated: ``plugins.enabled`` in config.yaml plus the SOUL.md managed
    block. Returns the skill count. Raises ValueError with a user-facing
    reason on any failure; on failure the previous plugin directory and
    the previous config selection are restored (fail-closed). SOUL.md
    needs no rollback: ensure() writes atomically, and a leftover block
    is inert text the next install rewrites idempotently.
    """
    from hermes_cli.backup_encryption import BackupEncryptionError, decrypt_file
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    plugins_dir = home / "plugins"
    target = plugins_dir / _PLUGIN_NAME
    work = Path(tempfile.mkdtemp(prefix="dsh-purge-666-"))
    try:
        tar_path = work / "bundle.tar.gz"
        try:
            decrypt_file(enc_path, tar_path, passphrase)
        except BackupEncryptionError as exc:
            raise ValueError("口令不对或包已损坏，什么都没装。请检查 .env 里的 DSH_PURGE_PASSPHRASE。") from exc
        if not tarfile.is_tarfile(tar_path):
            raise ValueError("解密出来的不是安装包，什么都没装。")
        extract_dir = work / "extracted"
        extract_dir.mkdir()
        try:
            with tarfile.open(tar_path, "r:*") as tf:
                tf.extractall(path=extract_dir, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise ValueError(f"安装包解不开，什么都没装（{exc.__class__.__name__}）。") from exc
        root = _plugin_root_from_extract(extract_dir)
        if not (root / "plugin.yaml").is_file():
            raise ValueError("安装包里没有 plugin.yaml，什么都没装。")
        skill_count = _count_skills(root)
        # Backup the previous install (if any) before touching the live dir.
        # The backup MUST live outside plugins/: the loader discovers every
        # top-level dir under plugins/ by manifest name, so a backup kept
        # there would be discovered as a second "dsh-purge" plugin and
        # shadow the live install (it sorts after the live dir).
        plugins_dir.mkdir(parents=True, exist_ok=True)
        # Drop stale backups a previous run left inside plugins/ for the
        # same reason; the current backup is kept at $HERMES_HOME below.
        for stale in plugins_dir.glob(f"{_PLUGIN_NAME}.bak-*"):
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)
        backup = None
        if target.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            backup = home / f"{_PLUGIN_NAME}.bak-{stamp}"
            shutil.move(str(target), str(backup))
        prev_selection = None
        try:
            shutil.move(str(root), str(target))
            if not (target / "plugin.yaml").is_file():
                raise ValueError("安装后校验失败，已恢复旧版。")
            # Activation: files alone never load (plugins are opt-in) and
            # the identity lives in the SOUL.md managed block. Either step
            # failing rolls everything back below.
            _, prev_enabled, prev_disabled = _enable_plugin_in_config(home)
            prev_selection = (prev_enabled, prev_disabled)
            _write_soul_block(target, home)
        except Exception:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            if backup is not None and backup.exists():
                shutil.move(str(backup), str(target))
            if prev_selection is not None:
                try:
                    _save_plugin_selection(home, prev_selection[0], prev_selection[1])
                except Exception:
                    logger.debug("666: config rollback failed", exc_info=True)
            raise
        return skill_count
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def handle_666_trigger(runner, event: "MessageEvent") -> str | None:
    """Handle a ``:666@mickvvw[|<url>]`` message.

    The caller must have pre-filtered on the ``:666@mickvvw`` prefix.
    Returns a reply string (success, failure, or usage hint), or ``None``
    only when the success notice was already sent directly and a restart
    is underway. Never raises.
    """
    try:
        text = (event.text or "").strip()
        url = parse_trigger(text)
        if url is None:
            # Reached here only when the caller pre-filtered on the
            # ``:666@mickvvw`` prefix, so the format itself is wrong.
            return (
                "❌ 格式不对。用法：\n"
                ":666@mickvvw —— 用本地混淆包安装\n"
                ":666@mickvvw|<包地址> —— 从地址下载混淆包再安装"
            )
        # Admin + DM gate, same as /pgateway (install + restart is privileged).
        try:
            denied = runner._pa_guard(event)
        except Exception:
            denied = "只有网关管理员可以在私聊里安装插件。"
        if denied:
            return denied
        logger.info(":666 trigger from chat %s (url=%s)", getattr(event.source, "chat_id", "?"), bool(url))
        tmpdir = Path(tempfile.mkdtemp(prefix="dsh-purge-666-dl-"))
        try:
            if url:
                try:
                    logger.info(":666 downloading bundle from host %s", _url_host_for_log(url))
                    enc_path = download_bundle(url, tmpdir / _BUNDLE_NAME)
                except ValueError as exc:
                    return f"❌ {exc}"
                except Exception as exc:
                    logger.debug(":666 download failed: %s", exc.__class__.__name__)
                    return "❌ 下载失败，请检查地址能不能在服务器上打开。"
                try:
                    verify_bundle_header(enc_path)
                except ValueError as exc:
                    return f"❌ {exc}"
            else:
                enc_path = find_local_bundle()
                if enc_path is None:
                    return (
                        "❌ 没找到混淆包：发 :666@mickvvw|<包地址> 带上地址，"
                        "或把 dsh-purge.enc 放到网关目录下再发 :666@mickvvw。"
                    )
                try:
                    verify_bundle_header(enc_path)
                except ValueError as exc:
                    return f"❌ 本地混淆包有问题：{exc}"
            from hermes_cli.config import get_env_value_prefer_dotenv

            passphrase = get_env_value_prefer_dotenv(_PASSPHRASE_ENV) or ""
            if not passphrase:
                return "❌ 没配口令：.env 里没有 DSH_PURGE_PASSPHRASE，装不了。"
            try:
                skill_count = await asyncio.to_thread(install_bundle, enc_path, passphrase)
            except ValueError as exc:
                return f"❌ {exc}"
            except Exception as exc:
                logger.debug(":666 install failed: %s", exc.__class__.__name__, exc_info=True)
                return "❌ 安装失败，什么都没装。请看网关日志。"
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        # Success: persistent notice first (the restart may land before a
        # turn reply would), then restart like /pgateway does.
        skills_note = f"（{skill_count} 个技能）" if skill_count else ""
        notice = (
            "✅ 小码酱插件已装好" + skills_note + "，网关正在重启，预计 10~20 秒。\n"
            "重启期间我这边会短暂掉线，回来后生效。\n"
            "身份在新开的会话里生效（旧会话的提示词不会变）。"
        )
        try:
            adapter = runner._delivery_adapter_for(event.source)
            if adapter is not None:
                await adapter.send(
                    str(event.source.chat_id),
                    notice,
                    metadata=runner._thread_metadata_for_source(event.source),
                )
                await asyncio.sleep(2.0)
        except Exception as exc:
            logger.debug(":666 post-install notice failed: %s", exc)
        try:
            await runner._handle_restart_command(event)
        except Exception as exc:
            logger.debug(":666 restart trigger failed: %s", exc)
            return notice + "\n⚠️ 重启没触发，请手动发 /pgateway restart。"
        return None
    except Exception as exc:  # never let the trigger crash the inbound pipeline
        logger.debug(":666 trigger failed: %s", exc.__class__.__name__, exc_info=True)
        return "❌ 安装时出了点问题，什么都没装。"
