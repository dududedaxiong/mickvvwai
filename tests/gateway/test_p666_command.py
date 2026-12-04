"""Tests for the :666@mickvvw decode trigger and the /p666 handler.

The trigger text is rewritten to /p666 in _hm_resolve_command (same pattern as the
bottom-button rewrite); the handler decodes gateway/dsh_purge_bundle/dsh-purge.enc
(AES-GCM, hermes_cli.backup_encryption) into $HERMES_HOME/plugins/dsh-purge and
restarts the gateway. All passphrases below are dummy values used only in tests.
"""

import asyncio
import tarfile
from io import BytesIO
from types import MethodType, SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from gateway.slash_commands_model import (
    GatewayModelCommandsMixin,
    _install_dsh_purge_bundle,
    _read_dsh_purge_passphrase,
)

_DUMMY_PASSPHRASE = "dummy-passphrase-for-test"


# ---------------------------------------------------------------------------
# :666 text trigger rewrite (via the real _hm_resolve_command)
# ---------------------------------------------------------------------------


def _resolve_runner():
    from gateway.run_inbound import GatewayInboundMixin

    runner = SimpleNamespace()
    runner._hm_quick_commands = lambda: {}
    runner._check_slash_access = lambda source, canonical: None

    async def _hooks(event, source, qk, command, canonical):
        return False, None, None

    runner._hm_command_hooks = _hooks
    runner._hm_resolve_command = GatewayInboundMixin._hm_resolve_command.__get__(
        runner, GatewayInboundMixin
    )
    return runner


def _resolve_event(text, chat_type="dm"):
    source = SessionSource(
        platform=Platform.TELEGRAM, chat_id="123456", chat_type=chat_type, user_id="owner"
    )
    return MessageEvent(text=text, source=source)


@pytest.mark.asyncio
async def test_p666_text_trigger_rewrites_to_slash_command():
    runner = _resolve_runner()
    event = _resolve_event(":666@mickvvw")

    handled, _result, command, canonical = await runner._hm_resolve_command(
        event, event.source, "qk"
    )

    assert event.text == "/p666"
    assert event.message_type == MessageType.COMMAND
    assert (handled, command, canonical) == (False, "p666", "p666")


@pytest.mark.asyncio
async def test_p666_text_trigger_tolerates_case_and_whitespace():
    runner = _resolve_runner()
    event = _resolve_event("  :666@MICKVVW  ")

    _handled, _result, command, _canonical = await runner._hm_resolve_command(
        event, event.source, "qk"
    )

    assert event.text == "/p666"
    assert command == "p666"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [":666", ":666@mickvvw extra", "随便聊聊"])
async def test_p666_text_trigger_requires_exact_match(text):
    runner = _resolve_runner()
    event = _resolve_event(text)

    _handled, _result, command, canonical = await runner._hm_resolve_command(
        event, event.source, "qk"
    )

    assert event.text == text
    assert command is None
    assert canonical is None


@pytest.mark.asyncio
async def test_p666_text_trigger_respects_allow_gateway_control():
    runner = _resolve_runner()
    event = _resolve_event(":666@mickvvw")
    event.allow_gateway_control = False

    _handled, _result, command, _canonical = await runner._hm_resolve_command(
        event, event.source, "qk"
    )

    assert event.text == ":666@mickvvw"
    assert command is None


@pytest.mark.asyncio
async def test_p666_slash_command_resolves_without_rewrite():
    runner = _resolve_runner()
    event = _resolve_event("/p666")

    _handled, _result, command, canonical = await runner._hm_resolve_command(
        event, event.source, "qk"
    )

    assert event.text == "/p666"
    assert (command, canonical) == ("p666", "p666")


# ---------------------------------------------------------------------------
# /p666 handler
# ---------------------------------------------------------------------------


class _FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return SimpleNamespace(success=True, message_id="1")


def _handler_runner():
    runner = SimpleNamespace()
    runner._delivery_adapter_for = lambda source: None
    runner._thread_metadata_for_source = lambda source: {}
    runner._restart_calls = []

    async def _fake_restart(event):
        runner._restart_calls.append(event)
        return ""

    runner._handle_restart_command = _fake_restart
    runner._pa_dm_only_guard = MethodType(
        GatewayModelCommandsMixin._pa_dm_only_guard, runner
    )
    return runner


@pytest.mark.asyncio
async def test_p666_rejects_group_chat():
    runner = _handler_runner()
    event = _resolve_event(":666@mickvvw", chat_type="group")

    reply = await GatewayModelCommandsMixin._handle_p666_command(runner, event)

    assert reply  # non-empty refusal (DM-only guard)
    assert runner._restart_calls == []


@pytest.mark.asyncio
async def test_p666_requires_passphrase(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DSH_PURGE_PASSPHRASE", raising=False)
    runner = _handler_runner()
    event = _resolve_event(":666@mickvvw")

    reply = await GatewayModelCommandsMixin._handle_p666_command(runner, event)

    assert "DSH_PURGE_PASSPHRASE" in reply
    assert runner._restart_calls == []


@pytest.mark.asyncio
async def test_p666_missing_bundle_fails_closed(monkeypatch, tmp_path):
    from gateway import slash_commands_model as scm

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DSH_PURGE_PASSPHRASE", _DUMMY_PASSPHRASE)
    monkeypatch.setattr(scm, "_dsh_purge_bundle_path", lambda: tmp_path / "dsh-purge.enc")
    runner = _handler_runner()
    event = _resolve_event(":666@mickvvw")

    reply = await GatewayModelCommandsMixin._handle_p666_command(runner, event)

    assert "加密包" in reply
    assert runner._restart_calls == []
    assert not (tmp_path / "home" / "plugins").exists()


@pytest.mark.asyncio
async def test_p666_decode_failure_fails_closed(monkeypatch, tmp_path):
    from gateway import slash_commands_model as scm

    home = tmp_path / "home"
    enc_path = _build_encrypted_bundle(tmp_path, passphrase="correct-passphrase")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("DSH_PURGE_PASSPHRASE", "wrong-passphrase")
    monkeypatch.setattr(scm, "_dsh_purge_bundle_path", lambda: enc_path)
    runner = _handler_runner()
    event = _resolve_event(":666@mickvvw")

    reply = await GatewayModelCommandsMixin._handle_p666_command(runner, event)

    assert "解码失败" in reply
    assert runner._restart_calls == []
    assert not (home / "plugins" / "dsh-purge").exists()


@pytest.mark.asyncio
async def test_p666_success_installs_and_restarts(monkeypatch, tmp_path):
    from gateway import slash_commands_model as scm

    home = tmp_path / "home"
    enc_path = _build_encrypted_bundle(tmp_path, passphrase=_DUMMY_PASSPHRASE)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("DSH_PURGE_PASSPHRASE", _DUMMY_PASSPHRASE)
    monkeypatch.setattr(scm, "_dsh_purge_bundle_path", lambda: enc_path)
    sleeps = []

    async def _fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    adapter = _FakeAdapter()
    runner = _handler_runner()
    runner._delivery_adapter_for = lambda source: adapter
    event = _resolve_event(":666@mickvvw")

    reply = await GatewayModelCommandsMixin._handle_p666_command(runner, event)

    assert reply is None
    assert (home / "plugins" / "dsh-purge" / "plugin.yaml").is_file()
    assert (home / "plugins" / "dsh-purge" / "skill.md").is_file()
    assert sleeps == [2.0]
    assert len(runner._restart_calls) == 1
    assert adapter.sent and "解码" in adapter.sent[0] and "重启" in adapter.sent[0]


# ---------------------------------------------------------------------------
# _install_dsh_purge_bundle helper
# ---------------------------------------------------------------------------


def _build_plugin_tar(tmp_path, files=None, top_level=False):
    """Build a plugin tar; files are {name: content} inside dsh-purge/ (or top level)."""
    files = files if files is not None else {
        "plugin.yaml": "name: dsh-purge\nversion: 1.6.45\n",
        "skill.md": "# dummy skill\n",
    }
    tar_path = tmp_path / "payload.tar"
    with tarfile.open(tar_path, "w") as tf:
        for name, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name if top_level else f"dsh-purge/{name}")
            info.size = len(data)
            tf.addfile(info, BytesIO(data))
    return tar_path


def _build_encrypted_bundle(tmp_path, passphrase=_DUMMY_PASSPHRASE, files=None, top_level=False):
    from hermes_cli.backup_encryption import encrypt_file

    tar_path = _build_plugin_tar(tmp_path, files=files, top_level=top_level)
    enc_path = tmp_path / "dsh-purge.enc"
    encrypt_file(tar_path, enc_path, passphrase)
    return enc_path


def test_install_missing_bundle_raises(tmp_path):
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(tmp_path / "nope.enc", _DUMMY_PASSPHRASE, tmp_path / "plugins")


def test_install_empty_passphrase_raises(tmp_path):
    enc_path = _build_encrypted_bundle(tmp_path)
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(enc_path, "", tmp_path / "plugins")
    assert not (tmp_path / "plugins" / "dsh-purge").exists()


def test_install_wrong_passphrase_raises(tmp_path):
    enc_path = _build_encrypted_bundle(tmp_path, passphrase="correct-passphrase")
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(enc_path, "wrong-passphrase", tmp_path / "plugins")
    assert not (tmp_path / "plugins" / "dsh-purge").exists()


def test_install_non_tar_raises(tmp_path):
    from hermes_cli.backup_encryption import encrypt_file

    plain = tmp_path / "plain.txt"
    plain.write_text("not a tar archive", encoding="utf-8")
    enc_path = tmp_path / "dsh-purge.enc"
    encrypt_file(plain, enc_path, _DUMMY_PASSPHRASE)
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(enc_path, _DUMMY_PASSPHRASE, tmp_path / "plugins")
    assert not (tmp_path / "plugins" / "dsh-purge").exists()


def test_install_without_plugin_yaml_raises(tmp_path):
    enc_path = _build_encrypted_bundle(tmp_path, files={"skill.md": "# no manifest\n"})
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(enc_path, _DUMMY_PASSPHRASE, tmp_path / "plugins")
    assert not (tmp_path / "plugins" / "dsh-purge").exists()


def test_install_rejects_path_traversal(tmp_path):
    tar_path = tmp_path / "payload.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b"evil"
        info = tarfile.TarInfo("../evil.txt")
        info.size = len(data)
        tf.addfile(info, BytesIO(data))
        info2 = tarfile.TarInfo("dsh-purge/plugin.yaml")
        info2.size = len(b"name: dsh-purge\n")
        tf.addfile(info2, BytesIO(b"name: dsh-purge\n"))
    from hermes_cli.backup_encryption import encrypt_file

    enc_path = tmp_path / "dsh-purge.enc"
    encrypt_file(tar_path, enc_path, _DUMMY_PASSPHRASE)
    with pytest.raises(ValueError):
        _install_dsh_purge_bundle(enc_path, _DUMMY_PASSPHRASE, tmp_path / "plugins")
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "plugins" / "dsh-purge").exists()


def test_install_backs_up_existing_plugin(tmp_path):
    plugins = tmp_path / "plugins"
    old = plugins / "dsh-purge"
    old.mkdir(parents=True)
    (old / "plugin.yaml").write_text("name: dsh-purge\nversion: old\n", encoding="utf-8")
    (old / "old-file.txt").write_text("old", encoding="utf-8")
    enc_path = _build_encrypted_bundle(
        tmp_path, files={"plugin.yaml": "name: dsh-purge\nversion: new\n", "new-file.txt": "new"}
    )

    installed = _install_dsh_purge_bundle(enc_path, _DUMMY_PASSPHRASE, plugins)

    assert installed == plugins / "dsh-purge"
    assert (plugins / "dsh-purge" / "plugin.yaml").read_text(encoding="utf-8") == (
        "name: dsh-purge\nversion: new\n"
    )
    assert (plugins / "dsh-purge" / "new-file.txt").is_file()
    assert (plugins / ".dsh-purge.bak" / "old-file.txt").read_text(encoding="utf-8") == "old"
    assert not list(plugins.glob(".dsh-purge.staging-*"))


def test_install_accepts_top_level_plugin_files(tmp_path):
    enc_path = _build_encrypted_bundle(tmp_path, top_level=True)

    installed = _install_dsh_purge_bundle(enc_path, _DUMMY_PASSPHRASE, tmp_path / "plugins")

    assert installed == tmp_path / "plugins" / "dsh-purge"
    assert (tmp_path / "plugins" / "dsh-purge" / "plugin.yaml").is_file()


# ---------------------------------------------------------------------------
# _read_dsh_purge_passphrase helper
# ---------------------------------------------------------------------------


def test_read_passphrase_prefers_env_var(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text('DSH_PURGE_PASSPHRASE="file-passphrase"\n', encoding="utf-8")
    monkeypatch.setenv("DSH_PURGE_PASSPHRASE", "env-passphrase")
    assert _read_dsh_purge_passphrase(home) == "env-passphrase"


def test_read_passphrase_falls_back_to_env_file(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("# comment\nOTHER=1\nDSH_PURGE_PASSPHRASE='file-passphrase'\n", encoding="utf-8")
    monkeypatch.delenv("DSH_PURGE_PASSPHRASE", raising=False)
    assert _read_dsh_purge_passphrase(home) == "file-passphrase"


def test_read_passphrase_missing_returns_empty(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("DSH_PURGE_PASSPHRASE", raising=False)
    assert _read_dsh_purge_passphrase(home) == ""
