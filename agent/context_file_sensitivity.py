"""Sensitive-path gate + secret redaction for project context files.

The re-injection boundary: after every compression the system prompt is
rebuilt (``conversation_compression._rebuild_system_prompt_at_boundary``) and
the workspace context files (AGENTS.md, .hermes.md, CLAUDE.md, .cursorrules,
SOUL.md) are re-read from disk into the fresh prompt. Two guards apply there:

* ``is_sensitive_workspace_path`` — a path that must never be re-injected
  (ported from dsh-compaction-weave's ``isSensitiveWorkspacePath``).
* ``redact_context_file_content`` — secret redaction of the file's content
  before it enters the prompt (strict mode, redact-before-truncate).

Deliberate deviations from weave (do not "fix" without a design note):

* weave excludes ``AGENTS.md`` / ``claude.md`` as host-instruction files. In
  Hermes those files ARE the project context — excluding them would delete
  the feature. They stay loadable; the threat scan plus content redaction is
  the control instead.
* weave's re-injector reads arbitrary workspace files, so it caps Top-5 /
  24KB total / 6KB per file. Hermes reads a fixed small set of instruction
  files already bounded by ``_get_context_file_max_chars``; the weave caps
  have no operative role here and are not re-implemented.
* The symlink-escape check is the part with teeth: a context-file candidate
  is a fixed instruction filename, so the basename list can almost never
  fire — but a symlinked ``AGENTS.md`` pointing at ``~/.hermes/.env`` or an
  SSH key would. ``candidate_within_root`` closes that.
"""

from __future__ import annotations

from pathlib import Path

# Exact basenames (case-insensitive) that are always sensitive.
_SENSITIVE_BASENAMES = frozenset({
    ".envrc", ".npmrc", ".netrc", ".pypirc", ".pgpass", ".my.cnf",
    "auth.json", ".vault-token", ".s3cfg", ".boto", ".htpasswd", ".htaccess",
    ".tfstate", "kubeconfig",
})

# Extensions (case-insensitive, incl. the dot) that are always sensitive.
_SENSITIVE_EXTENSIONS = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".p8", ".ppk", ".jks", ".keystore",
    ".kdbx", ".tfvars",
})

# Any file under a directory with one of these names is sensitive.
_SENSITIVE_DIR_NAMES = frozenset({".aws", ".gnupg", ".kube"})

# A path segment containing one of these substrings (case-insensitive) is
# sensitive: credential dirs, key filenames, secret dirs.
_SENSITIVE_SEGMENT_SUBSTRINGS = (
    "secret", "credential", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
)

# ``.ssh`` allowlist (weave's only exceptions): public keys and known hosts
# are not secrets.
_SSH_ALLOWLIST_BASENAMES = frozenset({"authorized_keys", "known_hosts"})

# Filename contains "token" + one of these suffixes → sensitive.
_TOKEN_NAME_EXTENSIONS = frozenset({".json", ".yaml", ".yml", ".txt", ".env"})


def _parts(path: Path) -> list[str]:
    return [part.lower() for part in path.parts if part not in ("/", "\\")]


def is_sensitive_workspace_path(path: str | Path, *, extra: tuple[str, ...] = ()) -> bool:
    """True when *path* must never be re-injected as a context file.

    Pure function (no config/filesystem reads): ``extra`` is the caller's
    additional list of basenames or path-segment substrings, matched
    case-insensitively. Pass the path RELATIVE to the workspace root: the
    segment-substring rule matches every segment it is given, so an absolute
    path under a ``secret``-named ancestor directory (a project folder, a
    temp dir) would wrongly flag every file under it — the caller
    (``prompt_builder._context_candidate_usable``) relativizes first. A bare
    absolute path is judged on all its segments, fail-closed.
    ``AGENTS.md`` / ``claude.md`` are deliberately NOT sensitive here (see
    the module docstring).
    """
    path = Path(path)
    name = path.name.lower()
    suffix = path.suffix.lower()
    parts = _parts(path)
    parent = parts[-2] if len(parts) >= 2 else ""

    # Allowlist first: .ssh public material is not a secret.
    if parent == ".ssh" and (name in _SSH_ALLOWLIST_BASENAMES or name.endswith(".pub")):
        return False

    if name == ".env" or name.startswith(".env."):
        return True
    if name in _SENSITIVE_BASENAMES:
        return True
    if suffix in _SENSITIVE_EXTENSIONS:
        return True
    if any(part in _SENSITIVE_DIR_NAMES for part in parts):
        return True
    if parent == ".git" and name == "config":
        return True
    if parent == ".docker" and name == "config.json":
        return True
    if any(sub in part for part in parts for sub in _SENSITIVE_SEGMENT_SUBSTRINGS):
        return True
    if "token" in name and suffix in _TOKEN_NAME_EXTENSIONS:
        return True
    if name.startswith("service-account") and suffix == ".json":
        return True
    if name.startswith("appsettings") and suffix == ".json":
        return True
    # Hermes's own secret-bearing files under the profile home.
    if ".hermes" in parts and (name in {"config.yaml", "config.yml"} or suffix == ".db"):
        return True
    for entry in extra:
        entry = entry.strip().lower()
        if not entry:
            continue
        if entry == name or any(entry in part for part in parts):
            return True
    return False


def candidate_within_root(path: Path, root: Path) -> Path | None:
    """Resolved *path* when it stays inside *root*, else ``None``.

    A symlinked context-file candidate that resolves outside the workspace
    (e.g. ``AGENTS.md`` → ``~/.hermes/.env``) is a workspace escape and must
    never load. ``None`` on unresolvable paths (symlink loops, vanished files)
    — fail closed.
    """
    try:
        # strict=True: a missing file or a dangling/looping symlink is
        # unresolvable, not a path inside the root — fail closed.
        resolved = path.resolve(strict=True)
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        return None
    if resolved == root_resolved or resolved.is_relative_to(root_resolved):
        return resolved
    return None


def redact_context_file_content(text: str, *, redact_base64_blobs: bool | None = None) -> str:
    """Redact a context file's content before it enters the prompt.

    Strict mode (``force=True`` + URL credentials), the same boundary as
    compaction summaries: the content persists in the rebuilt system prompt
    and re-enters every later turn. ``redact_base64_blobs=None`` reads
    ``compression.redact_base64_blobs`` (default True).
    """
    from agent.redact import redact_sensitive_text

    if redact_base64_blobs is None:
        redact_base64_blobs = redact_base64_blobs_from_config()
    return redact_sensitive_text(
        text, force=True, redact_url_credentials=True,
        redact_base64_blobs=redact_base64_blobs,
    )


def redact_base64_blobs_from_config() -> bool:
    """``compression.redact_base64_blobs`` (default True); unreadable config
    redacts (fail closed)."""
    try:
        from hermes_cli.config import load_config_readonly

        value = (load_config_readonly().get("compression") or {}).get("redact_base64_blobs")
    except Exception:  # health: allow BLE001 -- config load can fail on an unreadable/corrupt config.yaml (OSError, yaml errors, bad shape); the reader must never raise into the prompt build, and the fail-closed default (redact) applies.
        return True
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def sensitive_path_extra_from_config() -> tuple[str, ...]:
    """``compression.sensitive_path_extra`` as a tuple; unreadable config or a
    non-list value yields no extras."""
    try:
        from hermes_cli.config import load_config_readonly

        value = (load_config_readonly().get("compression") or {}).get("sensitive_path_extra")
    except Exception:  # health: allow BLE001 -- config load can fail on an unreadable/corrupt config.yaml (OSError, yaml errors, bad shape); the reader must never raise into the prompt build, and no extras is the safe default.
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value if isinstance(v, str) and v.strip())
    return ()
