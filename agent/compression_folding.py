"""Zero-cost folding for context compression (item ⑥).

Weave's idea, adapted to Hermes: before the model summary, shrink the
input deterministically — no LLM call, nothing leaves the process. Both
passes are fail-silent: anything unexpected returns the input unchanged
and the caller logs at debug level; folding never blocks compression.

Pass A — duplicate reads (``fold_duplicate_reads``): the same file read
twice is stale content; the older read (>= ``threshold_chars``) becomes a
one-line stub naming the newer read that supersedes it. The full text
stays in the session history (soft archive), so nothing is lost, only
folded out of the live context.

Pass B — head/tail masking (``mask_oversized_tool_results``): an oversized
successful tool output (> ``threshold_chars``) keeps its head and tail
(``head_chars`` / ``tail_chars``) with the middle omitted. The newest
``keep_recent_tools`` successful tool outputs stay verbatim — the model is
most likely still working with those — and the pending tool round is
spared entirely (its results are unread output the model asked for).

Not micro-compaction: Hermes already has ``agent/micro_compaction.py``
(a rolling per-turn summary, off by default). "Folding" here means
shrinking tool-result bodies in place, never a model call.

Layering with the existing prune passes in
``ContextCompressor._prune_old_tool_results``: Pass 2 already demotes old
tool results to one-line summaries, so masking runs on the protected tail
(the region Pass 2 does not touch). A masked body is still demotable by
the Pass 4 pressure pass when the tail itself overruns its soft ceiling,
and the lean tail demotion skips masked bodies (they are below its floor).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from agent.model_metadata import estimate_tokens_rough

# File-read tools whose repeated reads Pass A folds. ``skill_view`` reads
# skill files too, but its bodies are protected by the ghost-skill defense
# and must stay verbatim — never folded, never masked.
_READ_TOOL_NAMES = frozenset({"read_file"})

# Markers this module emits; a body carrying one is already folded and is
# never folded again.
_FOLD_STUB_MARKERS = ("superseded by a later read", "folded: head/tail kept")

# Stub bodies stay short so the existing prune passes recognise them as
# stubs (``_is_summary_stub``: ``[`` + `` chars)`` + < 400 chars) and
# leave them alone.
_MAX_STUB_PATH_CHARS = 60


@dataclass(frozen=True)
class FoldingConfig:
    """Zero-cost folding knobs (defaults mirror ``config_defaults``)."""

    enabled: bool = True
    threshold_chars: int = 2000
    head_chars: int = 200
    tail_chars: int = 200
    keep_recent_tools: int = 4


def _parse_args(tool_args: Any) -> dict:
    """Parse tool-call arguments as a JSON object; {} for anything else."""
    try:
        parsed = json.loads(tool_args) if tool_args else {}
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _read_path(tool_name: str, tool_args: Any) -> str | None:
    """File path of a ``read_file`` call, or None for any other tool."""
    if tool_name not in _READ_TOOL_NAMES:
        return None
    path = _parse_args(tool_args).get("path")
    if not isinstance(path, str):
        return None
    path = path.strip()
    return path or None


def _is_failed_tool_result(content: str) -> bool:
    """True for an error / refused tool result.

    Mirrors ``_payload_failure_suffix`` + the ``BLOCKED`` check in
    ``context_compressor`` (same rules: top-level ``error`` or
    ``success: false``, or a ``BLOCKED`` refusal). Local copy: this module
    must not import ``context_compressor`` — the compressor imports this
    module, so a back-import would be a module-level cycle.
    """
    payload = _parse_args(content)
    if payload.get("error") or payload.get("success") is False:
        return True
    return content.lstrip().startswith("BLOCKED")


def _is_already_folded(content: str) -> bool:
    """True when the body is already a fold stub, a demotion stub, or a
    dedup/image placeholder — folding it again would only destroy the
    reference it carries."""
    if any(marker in content for marker in _FOLD_STUB_MARKERS):
        return True
    if content.startswith(("[Duplicate tool output", "[screenshot removed")):
        return True
    return content.startswith("[") and " chars)" in content and len(content) < 400


def _short_path(path: str) -> str:
    return path if len(path) <= _MAX_STUB_PATH_CHARS else path[: _MAX_STUB_PATH_CHARS - 3] + "..."


def _saved_tokens(pairs: list[tuple[str, str]]) -> int:
    """Token savings of (before, after) replacements; <= 0 means no saving."""
    return sum(
        max(0, estimate_tokens_rough(before) - estimate_tokens_rough(after))
        for before, after in pairs
    )


def _tool_for(msg: dict[str, Any], call_id_to_tool: dict[str, tuple]) -> tuple[str, Any]:
    return call_id_to_tool.get(msg.get("tool_call_id", ""), ("unknown", ""))


def _duplicate_read_stub(path: str, n_chars: int, newer_idx: int) -> str:
    """One-line stub for a superseded read. Short by construction so the
    existing prune passes recognise it as a summary stub and skip it."""
    return (
        f"[read_file] {_short_path(path)} ({n_chars:,} chars) — superseded by a later read "
        f"(message #{newer_idx}); full text in session history"
    )


def fold_duplicate_reads(
    messages: list[dict[str, Any]], call_id_to_tool: dict[str, tuple], *,
    threshold_chars: int = 2000,
) -> tuple[list[dict[str, Any]], int]:
    """Pass A: fold older reads of a file that was read again later.

    Returns ``(messages, folded_count)``; the input list is returned
    unchanged (same object) when nothing qualifies or the fold would save
    no tokens. Only the replaced rows are copied — every other row is the
    original dict.
    """
    if not messages:
        return messages, 0
    newest: dict[str, int] = {}
    for i, msg in enumerate(messages):
        if msg.get("role") != "tool":
            continue
        path = _read_path(*_tool_for(msg, call_id_to_tool))
        if path:
            newest[path] = i
    if not newest:
        return messages, 0
    result = list(messages)
    folded = 0
    saved: list[tuple[str, str]] = []
    for i, msg in enumerate(messages):
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or len(content) < threshold_chars:
            continue
        path = _read_path(*_tool_for(msg, call_id_to_tool))
        if not path:
            continue
        later = newest.get(path, i)
        if later <= i:
            continue
        if _is_failed_tool_result(content) or _is_already_folded(content):
            continue
        stub = _duplicate_read_stub(path, len(content), later)
        result[i] = {**msg, "content": stub}
        folded += 1
        saved.append((content, stub))
    if folded and _saved_tokens(saved) <= 0:
        return messages, 0
    return result, folded


def _is_maskable(msg: dict[str, Any], call_id_to_tool: dict[str, tuple]) -> bool:
    """Whether the row is a successful tool result eligible for masking.
    ``skill_view`` bodies are excluded (ghost-skill defense: the model
    believes the skill is loaded, so its text must stay verbatim)."""
    if msg.get("role") != "tool":
        return False
    content = msg.get("content")
    if not isinstance(content, str) or not content:
        return False
    tool_name, _ = _tool_for(msg, call_id_to_tool)
    if tool_name == "skill_view":
        return False
    return not _is_failed_tool_result(content) and not _is_already_folded(content)


def _mask_text(msg: dict[str, Any], call_id_to_tool: dict[str, tuple], config: FoldingConfig) -> str:
    """Head/tail mask of one oversized tool result."""
    content = msg["content"]
    tool_name, tool_args = _tool_for(msg, call_id_to_tool)
    target = ""
    path = _read_path(tool_name, tool_args)
    if path:
        target = f" {_short_path(path)}"
    omitted = len(content) - config.head_chars - config.tail_chars
    return (
        f"[{tool_name}]{target} ({len(content):,} chars, folded: head/tail kept; "
        f"full text in session history)\n"
        f"{content[: config.head_chars]}\n"
        f"... [{omitted:,} chars omitted] ...\n"
        f"{content[-config.tail_chars:]}"
    )


def mask_oversized_tool_results(
    messages: list[dict[str, Any]], call_id_to_tool: dict[str, tuple], *,
    config: FoldingConfig, spared: range = range(0),
) -> tuple[list[dict[str, Any]], int]:
    """Pass B: mask oversized successful tool outputs to head + tail.

    The newest ``config.keep_recent_tools`` successful tool outputs stay
    verbatim, and rows in ``spared`` (the pending tool round) are never
    touched. Returns ``(messages, masked_count)``; the input list is
    returned unchanged (same object) when nothing qualifies, folding is
    disabled, or the mask would save no tokens.
    """
    if not config.enabled or not messages:
        return messages, 0
    maskable = [i for i, msg in enumerate(messages) if _is_maskable(msg, call_id_to_tool)]
    if not maskable:
        return messages, 0
    keep = max(0, config.keep_recent_tools)
    protected = set(maskable[-keep:]) if keep else set()
    result = list(messages)
    masked = 0
    saved: list[tuple[str, str]] = []
    for i in maskable:
        if i in protected or i in spared:
            continue
        content = messages[i]["content"]
        if len(content) <= config.threshold_chars:
            continue
        if len(content) <= config.head_chars + config.tail_chars:
            continue
        masked_text = _mask_text(messages[i], call_id_to_tool, config)
        result[i] = {**messages[i], "content": masked_text}
        masked += 1
        saved.append((content, masked_text))
    if masked and _saved_tokens(saved) <= 0:
        return messages, 0
    return result, masked
