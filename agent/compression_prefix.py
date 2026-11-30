"""Cache-friendly prefix preservation for context compression.

Weave's idea, adapted to Hermes: instead of rewriting the whole summary on
every compression, the model writes only the delta for the new segment and
the new checkpoint is the old summary text plus the delta, joined by a block
delimiter. The old bytes never change, so the stored summary — and the
prompt-cache prefix it rides in — survives across compressions. A full
rewrite ("merge") is the release valve when the block chain grows too long,
the stored summary reaches its token cap, or the old summary no longer fits
the summary input budget verbatim.

The stored summary stays one string (``ContextCompressor._previous_summary``);
blocks are delimited in-band, so rehydration from a transcript handoff,
session reset, and the deterministic fallback all keep working unchanged.
No new mutable state: the block count and the merge decision derive from
the stored text on every compression.

Not a cache guarantee: whether the upstream (GB relay, OpenAI-compatible)
actually hits prompt cache on the preserved prefix is unmeasured — the
benefit that is certain is smaller summary requests (a delta instead of a
full rewrite) and a cheaper audit (delta vs. new segment only).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from agent.model_metadata import estimate_messages_tokens_rough, estimate_tokens_rough

# Block separator inside a stored summary. Distinct from the merged-handoff
# delimiter and the summary end marker so block splitting never confuses
# them; a model echoing this exact line is the only collision, and a split
# there only triggers an early (safe) merge.
CHECKPOINT_BLOCK_DELIMITER = "\n\n--- COMPACTION CHECKPOINT CONTINUES BELOW ---\n\n"


@dataclass(frozen=True)
class PrefixSettings:
    """Cache-prefix knobs (defaults mirror ``config_defaults``)."""

    preserve_prefix: bool = True
    max_checkpoints: int = 4
    min_savings_tokens: int = 4096


def split_summary_blocks(summary: str | None) -> list[str]:
    """Split a stored summary body into checkpoint blocks (empty → [])."""
    if not summary:
        return []
    return [block.strip() for block in summary.split(CHECKPOINT_BLOCK_DELIMITER) if block.strip()]


def count_summary_blocks(summary: str | None) -> int:
    """Number of checkpoint blocks in a stored summary body."""
    return len(split_summary_blocks(summary))


def append_summary_delta(previous_summary: str | None, delta: str) -> str:
    """Deterministically append a delta block; the old bytes never change."""
    delta = (delta or "").strip()
    if not delta:
        return previous_summary or ""
    if not previous_summary or not previous_summary.strip():
        return delta
    return previous_summary.rstrip() + CHECKPOINT_BLOCK_DELIMITER + delta


def decide_summary_mode(
    previous_summary: str | None, settings: PrefixSettings, max_summary_tokens: int,
    summary_input_max_chars: int,
) -> tuple[str, Optional[str]]:
    """Decide how the next summary is produced.

    Returns ``(mode, reason)``: ``"fresh"`` (no previous summary),
    ``"incremental"`` (append a delta), or ``"rewrite"`` (merge: the model
    rewrites the whole summary). ``reason`` names the merge trigger, or is
    None when no merge applies.
    """
    if not previous_summary or not previous_summary.strip():
        return "fresh", None
    if not settings.preserve_prefix:
        return "rewrite", None
    blocks = split_summary_blocks(previous_summary)
    if len(blocks) >= settings.max_checkpoints:
        return "rewrite", (
            f"checkpoint block count {len(blocks)} reached max {settings.max_checkpoints}"
        )
    if len(previous_summary) > summary_input_max_chars:
        return "rewrite", "previous summary no longer fits the summary input budget verbatim"
    current_tokens = estimate_tokens_rough(previous_summary)
    if current_tokens >= max_summary_tokens:
        return "rewrite", (
            f"stored summary is ~{current_tokens} tokens, at/over the {max_summary_tokens}-token cap"
        )
    return "incremental", None


def estimate_incremental_savings(turn_tokens: int, delta_budget_tokens: int) -> int:
    """Rough tokens an incremental pass saves: replaced turns minus the delta budget."""
    return turn_tokens - delta_budget_tokens


class PrefixPreservationMixin:
    """Wiring for cache-friendly prefix preservation.

    Reads compressor state only; the decisions live in the pure functions
    above so they stay unit-testable without a compressor instance.
    """

    def _cache_prefix_settings(self) -> PrefixSettings:
        """Prefix settings, with defaults for ``__new__``-built compressors."""
        return PrefixSettings(
            preserve_prefix=bool(getattr(self, "cache_preserve_prefix", True)),
            max_checkpoints=max(1, int(getattr(self, "cache_max_checkpoints", 4))),
            min_savings_tokens=max(0, int(getattr(self, "cache_min_savings_tokens", 4096))),
        )

    def _decide_summary_mode(self) -> tuple[str, Optional[str]]:
        """Decide how the next summary is produced (fresh/incremental/rewrite).

        Incremental append is only valid for a summary chain established by
        a compaction in this session (``compression_count >= 1``). When the
        count is still 0, any previous summary present was rehydrated from a
        fossil handoff by the window scan — foreign material from a previous
        session that must be folded into a fresh rewrite, not preserved as
        this session's prefix (the continuity contract: a re-compaction
        replaces the old handoff, it does not duplicate it).
        """
        previous = getattr(self, "_previous_summary", None)
        if previous and previous.strip() and getattr(self, "compression_count", 0) < 1:
            return (
                "rewrite",
                "previous summary rehydrated from a fossil; folding it into a fresh summary",
            )
        return decide_summary_mode(
            previous,
            self._cache_prefix_settings(),
            self.max_summary_tokens,
            self._SUMMARY_INPUT_MAX_CHARS,
        )

    def _incremental_gate_applies(self, scan, display_tokens: int) -> bool:
        """Whether the min-savings gate may skip this incremental re-compression.

        The gate is a cache-friendly deferral for the steady-state auto path
        only. It must never block work that has to happen now:

        - a first compaction (``compression_count == 0``) is a fossil
          self-heal: the handoff came from a previous session and must fold;
        - a scan that rehydrated ``_previous_summary`` (``previous_summary_before``
          is empty) found a fossil, not the current session's summary;
        - a window with no handoff in it (``summary_indices`` empty, e.g. the
          handoff sits beyond a degenerate ``compress_end``) is running the
          cross-session guard, not an incremental refresh;
        - a call whose token trigger did not fire (``display_tokens`` below the
          threshold) was invoked directly — self-heal, fallback, manual
          ``/compress`` — not by the auto path, so there is nothing to defer.
        """
        if self.compression_count < 1:
            return False
        if not scan.previous_summary_before:
            return False
        if not scan.summary_indices:
            return False
        threshold = getattr(self, "_threshold_tokens", None)
        if threshold is None:
            try:
                threshold = self.threshold_tokens
            except AttributeError:
                # __new__-built compressor without a resolved threshold:
                # fail open and run the compression.
                return False
        return display_tokens >= threshold

    def _incremental_savings_too_small(self, turns_to_summarize: list[dict[str, Any]]) -> bool:
        """True when an incremental pass would save less than the configured minimum.

        The estimate is conservative: the delta is charged at its full
        budget, so a pass that clears the gate really saves at least that
        much; a short real delta only saves more.
        """
        settings = self._cache_prefix_settings()
        turn_tokens = estimate_messages_tokens_rough(turns_to_summarize)
        delta_budget = self._compute_summary_budget(turns_to_summarize)
        return (
            estimate_incremental_savings(turn_tokens, delta_budget)
            < settings.min_savings_tokens
        )
