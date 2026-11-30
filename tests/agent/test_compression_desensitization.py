"""Desensitization (item ④): pattern-table alignment, re-injection redaction,
sensitive-path gate, audit secret hard-block.

Behaviour contracts: a credential-shaped value must never reach the model
through the context-file re-injection boundary (prompt_builder), must never
land in a compaction summary (audit hard-block), and must never survive the
fallback renderer; sensitive workspace paths are never read at all; ordinary
text (git SHAs, plain prose) passes through untouched.
"""

from pathlib import Path

import pytest

from agent.compression_audit import REASON_SECRET, audit_summary
from agent.context_compressor import _compact_fallback_turn
from agent.context_file_sensitivity import (
    candidate_within_root,
    is_sensitive_workspace_path,
    redact_base64_blobs_from_config,
    redact_context_file_content,
    sensitive_path_extra_from_config,
)
from agent.prompt_builder import build_context_files_prompt, discover_context_files
from agent.redact import find_unredacted_secret, redact_github_token_fragments, redact_sensitive_text
from agent.context_file_sources import list_context_file_sources

# --- Fake secrets (never real credentials) -----------------------------------
SK = "sk-proj-abcdefghij1234567890"
GHP = "ghp_abcdefghij1234567890"
AKIA = "AKIAIOSFODNN7EXAMPLE"
ASIA = "ASIAIOSFODNN7EXAMPLE"
GOCSPX = "GOCSPX-abcdefghij1234567890"
WHSEC = "whsec_abcdefghij1234567890"
JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"
)
# NOTE: keep the token segment short (< 24 chars). A realistic 24-char token
# trips GitHub push protection (secret scanning flags it as a Slack webhook)
# and blocks the push; the detector only needs the URL shape, not a real token.
SLACK = "https://hooks.slack.com/services/T00000000/B00000000/FAKETOKEN"
DB_URL = "postgresql://user:s3cretpass@db.internal:5432/app"
BLOB = "aB1" * 15  # 45 mixed-case base64 chars, no prefix
GIT_SHA = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"
SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
PEM_CLOSED = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"
PEM_UNCLOSED = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n(trailing junk, no END line)"
CERT_UNCLOSED = "-----BEGIN CERTIFICATE-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n(trailing junk, no END line)"


def _turns(*user_texts: str) -> list[dict]:
    return [{"role": "user", "content": text} for text in user_texts]


def _proj(tmp_path: Path, files: dict[str, str]) -> Path:
    proj = tmp_path / "proj"
    for rel, content in files.items():
        path = proj / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return proj


# --- Redact pattern table: every shape in the boundary must mask ------------
class TestRedactPatternAlignment:
    @pytest.mark.parametrize(
        "secret",
        [SK, GHP, AKIA, ASIA, GOCSPX, WHSEC, JWT, SLACK, DB_URL],
    )
    def test_each_secret_shape_masks(self, secret):
        original = f"token is {secret} end"
        out = redact_sensitive_text(original, force=True)
        assert secret not in out
        # The mask form varies by shape: display mask (prefix...suffix),
        # stars (URL passwords), or [redacted] (webhooks) — the secret's
        # middle must be gone, not the word "redact".
        assert out != original
        assert "..." in out or "***" in out or "redacted" in out.lower()

    def test_pem_closed_masks(self):
        out = redact_sensitive_text(f"key:\n{PEM_CLOSED}", force=True)
        assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" not in out
        assert "REDACTED PRIVATE KEY" in out

    def test_pem_unclosed_masks_to_end(self):
        out = redact_sensitive_text(f"key:\n{PEM_UNCLOSED}", force=True)
        assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" not in out
        assert "(trailing junk, no END line)" not in out

    def test_certificate_unclosed_not_masked(self):
        # Public material is not a secret: an unclosed CERTIFICATE is left
        # alone (only the PRIVATE KEY family is masked when unterminated).
        out = redact_sensitive_text(f"cert:\n{CERT_UNCLOSED}", force=True)
        assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" in out

    def test_blob_masks_when_enabled(self):
        out = redact_sensitive_text(f"blob {BLOB} end", force=True, redact_base64_blobs=True)
        assert BLOB not in out
        assert "redacted-blob" in out

    def test_blob_survives_when_disabled(self):
        out = redact_sensitive_text(f"blob {BLOB} end", force=True, redact_base64_blobs=False)
        assert BLOB in out

    def test_git_sha_is_not_a_blob(self):
        out = redact_sensitive_text(f"commit {GIT_SHA} end", force=True, redact_base64_blobs=True)
        assert GIT_SHA in out

    def test_sha256_hex_is_not_a_blob(self):
        out = redact_sensitive_text(f"hash {SHA256} end", force=True, redact_base64_blobs=True)
        assert SHA256 in out

    def test_publishable_key_not_masked(self):
        # Bare pk- is a publishable key, not a secret; only the pk-lf-
        # family is covered (documented skip).
        out = redact_sensitive_text("key pk-abcdefghij1234567890 end", force=True)
        assert "pk-abcdefghij1234567890" in out


# --- Detection-only helper: finds what the redactor must not miss -----------
class TestFindUnredactedSecret:
    def test_finds_sk_prefix(self):
        assert find_unredacted_secret(f"token {SK}\nnext") == ("prefix:sk-", 0)

    def test_finds_github_token(self):
        assert find_unredacted_secret(f"x {GHP}") == ("prefix:ghp_", 0)

    def test_finds_jwt(self):
        assert find_unredacted_secret(f"auth {JWT}") == ("jwt", 0)

    def test_finds_base64_blob(self):
        assert find_unredacted_secret(f"data {BLOB}") == ("base64-blob", 0)

    def test_finds_pem(self):
        assert find_unredacted_secret(PEM_CLOSED) == ("private-key", 0)

    def test_finds_pem_unclosed(self):
        assert find_unredacted_secret(PEM_UNCLOSED) == ("private-key-unclosed", 0)

    def test_certificate_is_not_a_secret(self):
        assert find_unredacted_secret(CERT_UNCLOSED) is None

    def test_finds_slack_webhook(self):
        assert find_unredacted_secret(SLACK) == ("slack-webhook", 0)

    def test_finds_url_credential(self):
        assert find_unredacted_secret(DB_URL) == ("url-credential", 0)

    def test_line_number_is_second_line(self):
        assert find_unredacted_secret(f"clean line\ntoken {SK}") == ("prefix:sk-", 1)

    def test_clean_text_returns_none(self):
        assert find_unredacted_secret("plain prose, no secrets here") is None

    def test_git_sha_returns_none(self):
        assert find_unredacted_secret(f"commit {GIT_SHA}") is None

    def test_display_mask_returns_none(self):
        # A display mask (sk-proj-...EFGH) is already redacted by design.
        assert find_unredacted_secret("key sk-proj-...EFGH shown") is None

    def test_already_redacted_markers_return_none(self):
        assert find_unredacted_secret("key «redacted:sk-…» here") is None
        assert find_unredacted_secret("key *** here") is None
        assert find_unredacted_secret("key [REDACTED PRIVATE KEY] here") is None


# --- Fallback fragment pass ---------------------------------------------------
class TestGithubTokenFragments:
    def test_short_fragment_masks(self):
        assert redact_github_token_fragments("leaked ghp_abc here") == "leaked [REDACTED] here"

    def test_dotted_fragment_masks(self):
        assert redact_github_token_fragments("x ghp_ab.cd-ef y") == "x [REDACTED] y"

    def test_plain_text_untouched(self):
        assert redact_github_token_fragments("no tokens here") == "no tokens here"


# --- Sensitive-path predicate -------------------------------------------------
class TestSensitivePathPredicate:
    @pytest.mark.parametrize(
        "rel",
        [
            ".env",
            ".env.production",
            ".env.local",
            "secrets.yaml",
            "config/credentials.json",
            "id_rsa",
            ".ssh/id_ed25519",
            "deploy.pem",
            "key.key",
            "store.p12",
            "service-account-prod.json",
            ".aws/credentials",
            ".gnupg/pubring.kbx",
            ".kube/config",
            ".docker/config.json",
            ".git/config",
            ".hermes/config.yaml",
            ".hermes/state.db",
            "notes/token.txt",
        ],
    )
    def test_sensitive_paths(self, rel):
        assert is_sensitive_workspace_path(Path("/proj") / rel)

    @pytest.mark.parametrize(
        "rel",
        ["AGENTS.md", "README.md", "src/main.py", "docs/guide.md", "notes/todo.txt", ".ssh/known_hosts"],
    )
    def test_allowed_paths(self, rel):
        assert not is_sensitive_workspace_path(Path("/proj") / rel)

    def test_bare_db_is_not_sensitive(self):
        # Only Hermes's own profile-home databases are sensitive; a bare
        # app.db elsewhere in the workspace is ordinary data.
        assert not is_sensitive_workspace_path(Path("/proj/app.db"))
        assert not is_sensitive_workspace_path(Path("/proj/data/state.db"))

    def test_extra_entries_extend_the_list(self):
        assert not is_sensitive_workspace_path(Path("/proj/custom-keys.json"))
        assert is_sensitive_workspace_path(
            Path("/proj/custom-keys.json"), extra=("custom-keys.json",)
        )
        assert is_sensitive_workspace_path(Path("/proj/x/secrets.env"), extra=(".env",))


# --- Workspace containment ----------------------------------------------------
class TestCandidateWithinRoot:
    def test_symlink_inside_root_resolves(self, tmp_path):
        proj = tmp_path / "proj"
        target = proj / "docs" / "guide.md"
        target.parent.mkdir(parents=True)
        target.write_text("guide", encoding="utf-8")
        link = proj / "AGENTS.md"
        link.symlink_to(target)
        assert candidate_within_root(link, proj) == target.resolve()

    def test_symlink_outside_root_returns_none(self, tmp_path):
        proj = tmp_path / "proj"
        proj.mkdir()
        outside = tmp_path / "outside" / "secret.md"
        outside.parent.mkdir(parents=True)
        outside.write_text(f"key {SK}", encoding="utf-8")
        link = proj / "AGENTS.md"
        link.symlink_to(outside)
        assert candidate_within_root(link, proj) is None

    def test_unresolvable_path_returns_none(self, tmp_path):
        proj = tmp_path / "proj"
        proj.mkdir()
        assert candidate_within_root(proj / "missing.md", proj) is None


# --- Re-injection boundary: prompt_builder ------------------------------------
class TestReinjectRedaction:
    def test_agents_md_secret_is_redacted(self, tmp_path):
        proj = _proj(tmp_path, {"AGENTS.md": f"# Rules\napi key is {SK}\nplain text"})
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert SK not in out
        assert "plain text" in out

    def test_soul_md_secret_is_redacted(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        (home / "SOUL.md").write_text(f"# Soul\ntoken {GHP}\n", encoding="utf-8")
        proj = _proj(tmp_path, {"README.md": "hi"})
        out = build_context_files_prompt(cwd=str(proj), home_override=home)
        assert GHP not in out
        assert "# Soul" in out

    def test_cursorrules_secret_is_redacted(self, tmp_path):
        proj = _proj(tmp_path, {".cursorrules": f"rule: password is {DB_URL}"})
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert "s3cretpass" not in out
        assert "rule:" in out

    def test_symlink_escape_is_never_read(self, tmp_path):
        proj = tmp_path / "proj"
        proj.mkdir()
        outside = tmp_path / "outside" / "secret.md"
        outside.parent.mkdir(parents=True)
        outside.write_text(f"OUTSIDE-SECRET key {SK}", encoding="utf-8")
        (proj / "AGENTS.md").symlink_to(outside)
        assert discover_context_files(proj) == []
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert SK not in out
        assert "OUTSIDE-SECRET" not in out
        assert out == ""

    def test_secret_named_ancestor_dir_does_not_drop_files(self, tmp_path):
        # Regression: the segment-substring rule ("secret") matched every
        # ancestor directory, so a workspace under a secret-named folder
        # (or a pytest tmp dir) lost all its context files. Sensitivity is
        # judged on the path inside the workspace only.
        proj = tmp_path / "my-secret-app"
        proj.mkdir()
        (proj / "AGENTS.md").write_text("plain rules", encoding="utf-8")
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert "plain rules" in out

    def test_symlink_inside_root_still_loads(self, tmp_path):
        proj = tmp_path / "proj"
        docs = proj / "docs"
        docs.mkdir(parents=True)
        (docs / "guide.md").write_text("inside guide text", encoding="utf-8")
        (proj / "AGENTS.md").symlink_to(docs / "guide.md")
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert "inside guide text" in out

    def test_secret_straddling_truncation_boundary_is_redacted(self, tmp_path, monkeypatch):
        # Redaction runs BEFORE truncation: a key cut in half by the cap must
        # not leak its head half into the prompt.
        import agent.prompt_builder as pb

        monkeypatch.setattr(
            pb, "_config_readonly", lambda what: {"context_file_max_chars": 200}
        )
        # Section body is "## AGENTS.md\n\n" (14 chars) + content; head keeps
        # 140 body chars (70%) -> content chars 0..125. The key starts at
        # content offset 105, so without redact-first the head would hold
        # its first 21 raw chars; with redact-first the head holds the full
        # display mask instead (mask at body 119..131 < 140).
        content = "x" * 100 + f" key {SK} " + "y" * 200
        proj = _proj(tmp_path, {"AGENTS.md": content})
        out = build_context_files_prompt(cwd=str(proj), skip_soul=True)
        assert SK not in out
        assert "sk-proj-" not in out
        assert "sk-pro...7890" in out

    def test_sensitive_extra_from_config_filters_discover(self, tmp_path, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(
            cfg_mod,
            "load_config_readonly",
            lambda: {"compression": {"sensitive_path_extra": ["AGENTS.md"]}},
        )
        proj = _proj(tmp_path, {"AGENTS.md": "rules", "README.md": "hi"})
        kinds = [kind for kind, _label, _path, _content in discover_context_files(proj)]
        assert "agents_md" not in kinds

    def test_manifest_mirrors_prompt_filter(self, tmp_path):
        proj = _proj(tmp_path, {"AGENTS.md": f"key {SK}"})
        sources = list_context_file_sources(cwd=str(proj), skip_soul=True)
        assert sources and sources[0]["label"] == "AGENTS.md"
        assert SK not in (sources[0].get("content") or "")


# --- Audit: secret in summary is a hard block ---------------------------------
class TestAuditSecretBlock:
    def test_summary_with_sk_key_is_hard_rejected(self):
        result = audit_summary(_turns("do the thing"), f"used key {SK} to call")
        assert not result.ok
        secret = [i for i in result.lost if i.reason == REASON_SECRET]
        assert len(secret) == 1
        assert secret[0].hard
        assert SK not in secret[0].line
        assert SK not in secret[0].detail

    def test_summary_with_blob_is_hard_rejected(self):
        result = audit_summary(_turns("do the thing"), f"stored blob {BLOB}")
        assert not result.ok
        assert any(i.reason == REASON_SECRET for i in result.lost)

    def test_redacted_marker_summary_passes_secret_check(self):
        result = audit_summary(
            _turns("timeout 30 seconds"),
            "Timeout 30 seconds. Key was «redacted:sk-…».",
        )
        assert result.ok

    def test_clean_summary_passes(self):
        result = audit_summary(_turns("timeout 30 seconds"), "Timeout 30 seconds.")
        assert result.ok


# --- Fallback renderer --------------------------------------------------------
class TestFallbackTurnFragments:
    def test_short_fragment_in_head_is_masked(self):
        # 700-char cap fires (elide keeps the head); a short ghp_ fragment
        # below the 10-char prefix floor must still not survive.
        text = "filler " * 90 + "leaked ghp_abc here " + "tail " * 90
        assert len(text) > 700
        out = _compact_fallback_turn(text)
        assert "ghp_" not in out

    def test_full_token_in_head_is_masked(self):
        text = "filler " * 90 + f"token {GHP} here " + "tail " * 90
        assert len(text) > 700
        out = _compact_fallback_turn(text)
        assert "ghp_" not in out
        assert GHP not in out

    def test_plain_text_untouched(self):
        out = _compact_fallback_turn("plain prose, no secrets")
        assert out == "plain prose, no secrets"


# --- Config invariant: every new key has a runtime reader ---------------------
class TestConfigReaders:
    def test_blob_flag_off_disables_blob_redaction(self, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(
            cfg_mod, "load_config_readonly", lambda: {"compression": {"redact_base64_blobs": False}}
        )
        assert redact_base64_blobs_from_config() is False
        assert BLOB in redact_context_file_content(f"blob {BLOB}")

    def test_blob_flag_on_enables_blob_redaction(self, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(
            cfg_mod, "load_config_readonly", lambda: {"compression": {"redact_base64_blobs": True}}
        )
        assert redact_base64_blobs_from_config() is True
        assert BLOB not in redact_context_file_content(f"blob {BLOB}")

    def test_blob_flag_missing_defaults_true(self, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(cfg_mod, "load_config_readonly", lambda: {"compression": {}})
        assert redact_base64_blobs_from_config() is True

    def test_sensitive_path_extra_reader(self, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(
            cfg_mod,
            "load_config_readonly",
            lambda: {"compression": {"sensitive_path_extra": ["custom-keys.json", 42]}},
        )
        assert sensitive_path_extra_from_config() == ("custom-keys.json",)

    def test_keys_reach_runtime_through_real_config_file(self):
        # hermes_cli invariant: a registered key must be read through the
        # loader the consuming surface uses. The conftest sandboxes
        # HERMES_HOME per test, so writing config.yaml there is safe; the
        # loader caches on the file signature, so the new file is picked up.
        import os

        home = Path(os.environ["HERMES_HOME"])
        (home / "config.yaml").write_text(
            "compression:\n"
            "  redact_base64_blobs: false\n"
            "  sensitive_path_extra:\n"
            "    - custom-keys.json\n",
            encoding="utf-8",
        )
        assert redact_base64_blobs_from_config() is False
        assert sensitive_path_extra_from_config() == ("custom-keys.json",)
        assert BLOB in redact_context_file_content(f"blob {BLOB}")
        assert is_sensitive_workspace_path(
            Path("/proj/custom-keys.json"), extra=sensitive_path_extra_from_config()
        )
