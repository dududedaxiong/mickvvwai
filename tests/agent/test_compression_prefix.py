"""Cache-friendly prefix preservation (agent/compression_prefix.py + hooks).

Behaviour contracts: a second compression appends a delta to the first
summary byte-identically (old blocks never change); the delta covers only
the new segment; at max_checkpoints blocks (or the token cap) the next
compression merges (full rewrite, one block); a tiny new segment waits
(min-savings gate) unless forced; the audit still guards the delta.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.agent_init import _parse_compression_config
from agent.compression_prefix import (
    CHECKPOINT_BLOCK_DELIMITER,
    PrefixSettings,
    append_summary_delta,
    count_summary_blocks,
    decide_summary_mode,
    estimate_incremental_savings,
    split_summary_blocks,
)
from agent.context_compressor import (
    COMPRESSED_SUMMARY_HAS_USER_TURN_KEY,
    COMPRESSED_SUMMARY_METADATA_KEY,
    ContextCompressor,
)
from hermes_cli.config import DEFAULT_CONFIG

_FIRST_SUMMARY = """## Goal
Design option A.

## Constraints & Preferences
- Keep the design simple.

## Completed Actions
1. READ design.md — reviewed option A [tool: read_file]

## Active State
Option A is under discussion."""

_DELTA = """## Goal
Design option B.

## Completed Actions
2. READ design-b.md — reviewed option B [tool: read_file]

## Active State
Option B is under discussion."""

_NARRATIVE_TURNS_1 = [
    {"role": "user", "content": "我们讨论了 A 方案的设计。"},
    {"role": "assistant", "content": "A 方案已记录。"},
]

_NARRATIVE_TURNS_2 = [
    {"role": "user", "content": "我们继续讨论 B 方案。"},
    {"role": "assistant", "content": "B 方案已记录。"},
]

_TIMEOUT_TURNS = [{"role": "user", "content": "超时时间必须设为 30 秒，至少重试 3 次。"}]
_BAD_DELTA = "## Constraints & Preferences\n- 超时时间 50 秒，至少重试 3 次。"
_GOOD_DELTA = "## Constraints & Preferences\n- 超时时间 30 秒，至少重试 3 次。"


def _mock_llm(compressor, summaries):
    """Patch _call_summary_llm to return each summary in turn; return prompts seen."""
    prompts: list[str] = []

    def _call(prompt, _started_at):
        prompts.append(prompt)
        return summaries[min(len(prompts) - 1, len(summaries) - 1)]

    return patch.object(compressor, "_call_summary_llm", side_effect=_call), prompts


@pytest.fixture()
def compressor() -> ContextCompressor:
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        instance = ContextCompressor(
            model="test/model",
            threshold_percent=0.50,
            protect_first_n=0,
            protect_last_n=2,
            quiet_mode=True,
            tail_mode="legacy",
            audit_retry_delay_ms=0,
        )
    instance.tail_token_budget = 80
    return instance


# --- Pure module: blocks --------------------------------------------------------


def test_split_and_count_blocks():
    assert split_summary_blocks(None) == []
    assert split_summary_blocks("") == []
    assert split_summary_blocks("one") == ["one"]
    assert count_summary_blocks("a" + CHECKPOINT_BLOCK_DELIMITER + "b") == 2
    assert count_summary_blocks(_FIRST_SUMMARY) == 1


def test_append_delta_keeps_old_bytes():
    new = append_summary_delta(_FIRST_SUMMARY, _DELTA)
    assert new.startswith(_FIRST_SUMMARY)
    assert new == _FIRST_SUMMARY + CHECKPOINT_BLOCK_DELIMITER + _DELTA
    assert count_summary_blocks(new) == 2
    assert append_summary_delta(None, _DELTA) == _DELTA
    assert append_summary_delta("", _DELTA) == _DELTA
    # An empty delta never appends an empty block.
    assert append_summary_delta(_FIRST_SUMMARY, "  ") == _FIRST_SUMMARY


def test_decide_mode_fresh_incremental_rewrite():
    settings = PrefixSettings()
    assert decide_summary_mode(None, settings, 6000, 70_000) == ("fresh", None)
    assert decide_summary_mode("  ", settings, 6000, 70_000) == ("fresh", None)
    assert decide_summary_mode(_FIRST_SUMMARY, settings, 6000, 70_000) == ("incremental", None)
    assert decide_summary_mode(
        _FIRST_SUMMARY, PrefixSettings(preserve_prefix=False), 6000, 70_000
    )[0] == "rewrite"


def test_decide_mode_merges_at_max_blocks():
    four = CHECKPOINT_BLOCK_DELIMITER.join(f"block {i}" for i in range(4))
    mode, reason = decide_summary_mode(four, PrefixSettings(), 6000, 70_000)
    assert mode == "rewrite"
    assert "block count 4" in reason
    three = CHECKPOINT_BLOCK_DELIMITER.join(f"block {i}" for i in range(3))
    assert decide_summary_mode(three, PrefixSettings(), 6000, 70_000)[0] == "incremental"


def test_decide_mode_merges_at_token_cap():
    # ~7500 tokens >= 6000 cap.
    mode, reason = decide_summary_mode("x" * 30000, PrefixSettings(), 6000, 70_000)
    assert mode == "rewrite"
    assert "cap" in reason


def test_decide_mode_merges_when_previous_no_longer_fits_verbatim():
    mode, reason = decide_summary_mode("x" * 70_001, PrefixSettings(), 6000, 70_000)
    assert mode == "rewrite"
    assert "verbatim" in reason


def test_estimate_incremental_savings():
    assert estimate_incremental_savings(10000, 2000) == 8000
    assert estimate_incremental_savings(1000, 2000) == -1000


# --- Config ---------------------------------------------------------------------


def _agent():
    return SimpleNamespace(model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True)


def test_cache_prefix_config_defaults_match():
    cs = _parse_compression_config(_agent(), {})
    assert cs.cache_preserve_prefix == DEFAULT_CONFIG["compression"]["cache_preserve_prefix"]
    assert cs.cache_max_checkpoints == DEFAULT_CONFIG["compression"]["cache_max_checkpoints"]
    assert cs.cache_min_savings_tokens == DEFAULT_CONFIG["compression"]["cache_min_savings_tokens"]


def test_cache_prefix_config_overrides_parse():
    cs = _parse_compression_config(
        _agent(),
        {"compression": {
            "cache_preserve_prefix": False,
            "cache_max_checkpoints": 2,
            "cache_min_savings_tokens": 100,
        }},
    )
    assert cs.cache_preserve_prefix is False
    assert cs.cache_max_checkpoints == 2
    assert cs.cache_min_savings_tokens == 100


# --- Incremental append ---------------------------------------------------------


def test_second_compression_appends_delta_byte_identical(compressor):
    call_patch, prompts = _mock_llm(compressor, [_FIRST_SUMMARY, _DELTA])
    with call_patch:
        first = compressor._generate_summary(_NARRATIVE_TURNS_1)
        # Simulate _finalize_compressed: the first compaction established
        # this session's summary chain, so the second one may append.
        compressor.compression_count = 1
        second = compressor._generate_summary(_NARRATIVE_TURNS_2)
    assert first is not None and second is not None
    first_body = ContextCompressor._strip_summary_prefix(first)
    second_body = ContextCompressor._strip_summary_prefix(second)
    # The old summary is a byte prefix of the new one: nothing was rewritten.
    assert second_body.startswith(first_body)
    assert count_summary_blocks(second_body) == 2
    assert "Design option B" in second_body
    assert "Design option A" in second_body
    assert compressor._last_summary_incremental is True
    # The first prompt is the fresh form; the second sends the old summary
    # verbatim and asks for only the delta.
    assert "INCREMENTALLY" not in prompts[0]
    assert "INCREMENTALLY" in prompts[1]
    assert "ONLY the delta" in prompts[1]
    assert "Design option A" in prompts[1]
    assert "B 方案" in prompts[1]


def test_preserve_off_rewrites_whole_summary(compressor):
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        no_prefix = ContextCompressor(
            model="test/model", quiet_mode=True, tail_mode="legacy",
            audit_retry_delay_ms=0, cache_preserve_prefix=False,
        )
    no_prefix.tail_token_budget = 80
    no_prefix._previous_summary = _FIRST_SUMMARY
    rewritten = "## Goal\nRewritten whole summary.\n\n## Active State\nFresh state."
    call_patch, prompts = _mock_llm(no_prefix, [rewritten])
    with call_patch:
        result = no_prefix._generate_summary(_NARRATIVE_TURNS_2)
    assert result is not None
    assert "Design option A" not in result
    assert "Rewritten whole summary" in result
    assert no_prefix._last_summary_incremental is False
    assert "INCREMENTALLY" not in prompts[0]


def test_fossil_summary_folds_into_fresh_rewrite(compressor):
    """A previous summary on a fresh compressor is a fossil, not a prefix.

    Regression (continuity contract): a re-compaction replaces the old
    handoff instead of duplicating it. Incremental append is only for a
    chain established by a compaction in this session (compression_count
    >= 1); a fossil from a previous session folds into a fresh rewrite.
    """
    compressor._previous_summary = _FIRST_SUMMARY
    assert compressor.compression_count == 0
    rewritten = "## Goal\nRewritten whole summary.\n\n## Active State\nFresh state."
    call_patch, prompts = _mock_llm(compressor, [rewritten])
    with call_patch:
        result = compressor._generate_summary(_NARRATIVE_TURNS_2)
    assert result is not None
    assert "Design option A" not in result
    assert "Rewritten whole summary" in result
    assert compressor._last_summary_incremental is False
    assert "INCREMENTALLY" not in prompts[0]
    assert "PREVIOUS SUMMARY:" in prompts[0]


def test_merge_at_max_checkpoints_rewrites_whole(compressor):
    blocks = [f"## Goal\nBlock {i} work." for i in range(4)]
    compressor._previous_summary = CHECKPOINT_BLOCK_DELIMITER.join(blocks)
    merged = "## Goal\nMerged whole summary.\n\n## Completed Actions\n1. DONE everything [tool: read_file]"
    call_patch, prompts = _mock_llm(compressor, [merged])
    with call_patch:
        result = compressor._generate_summary(_NARRATIVE_TURNS_2)
    assert result is not None
    body = ContextCompressor._strip_summary_prefix(result)
    assert count_summary_blocks(body) == 1
    assert "Merged whole summary" in body
    assert "Block 0 work" not in body
    assert compressor._last_summary_incremental is False
    assert "INCREMENTALLY" not in prompts[0]


def test_merge_when_stored_summary_at_token_cap(compressor):
    compressor.max_summary_tokens = 5000
    # ~5250 tokens >= 5000 cap.
    compressor._previous_summary = "x" * 21000
    merged = "## Goal\nMerged whole summary."
    call_patch, _prompts = _mock_llm(compressor, [merged])
    with call_patch:
        result = compressor._generate_summary(_NARRATIVE_TURNS_2)
    assert result is not None
    assert "Merged whole summary" in result
    assert "x" * 100 not in result
    assert compressor._last_summary_incremental is False


# --- Audit still guards the delta -------------------------------------------------


def test_audit_rejects_bad_delta_then_commits_good_one(compressor, monkeypatch):
    monkeypatch.setattr(
        "agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None
    )
    compressor._previous_summary = _FIRST_SUMMARY
    # The audit guards an incremental delta, so simulate the established
    # chain (a compaction already ran in this session).
    compressor.compression_count = 1
    call_patch, prompts = _mock_llm(compressor, [_BAD_DELTA, _GOOD_DELTA])
    with call_patch:
        result = compressor._generate_summary(_TIMEOUT_TURNS)
    assert result is not None
    assert "30 秒" in result
    assert "50 秒" not in result
    assert len(prompts) == 2
    assert "AUDIT REPAIR FEEDBACK" in prompts[1]
    # The correction retry stays incremental: it still asks for only the delta.
    assert "INCREMENTALLY" in prompts[1]
    assert compressor._last_audit_result is None
    body = ContextCompressor._strip_summary_prefix(result)
    assert body.startswith(_FIRST_SUMMARY)
    assert count_summary_blocks(body) == 2


# --- Min-savings gate ---------------------------------------------------------------


def _handoff_messages(compressor):
    handoff = {
        "role": "user",
        "content": ContextCompressor._with_summary_prefix(_FIRST_SUMMARY),
        COMPRESSED_SUMMARY_METADATA_KEY: True,
        COMPRESSED_SUMMARY_HAS_USER_TURN_KEY: True,
    }
    return [
        {"role": "system", "content": "You are a helper."},
        handoff,
        {"role": "user", "content": "继续。"},
        {"role": "assistant", "content": "好的。"},
        {"role": "user", "content": "再继续。"},
        {"role": "assistant", "content": "明白。"},
    ]


def test_tiny_new_segment_waits_for_more_material(compressor):
    compressor._previous_summary = _FIRST_SUMMARY
    # Steady-state auto path: this session already compacted once, and the
    # token trigger fired (90_000 >= 0.50 * 100_000). Only then may the gate
    # defer a tiny new segment.
    compressor.compression_count = 1
    # Pin the threshold: outside the fixture the model-metadata probe
    # fails in this sandbox and the context falls back to 256,000 tokens,
    # which would move the threshold above the trigger value below.
    compressor.threshold_tokens = 50_000
    # The handoff row carries ~2KB of SUMMARY_PREFIX, so the tail budget
    # must clear it for the window to hold a real turn after the handoff.
    compressor.tail_token_budget = 2000
    messages = _handoff_messages(compressor)
    call_patch, prompts = _mock_llm(compressor, [_DELTA])
    with call_patch:
        result = compressor.compress(messages, current_tokens=90_000)
    assert result == messages
    assert len(prompts) == 0  # no summary call was made
    assert compressor._previous_summary == _FIRST_SUMMARY


def test_gate_does_not_fire_without_token_trigger(compressor):
    """Direct/self-heal calls must still compress: the gate is auto-path only.

    Regression: the gate first shipped without a trigger check and blocked
    every small re-compaction, including fossil self-heal and fallback runs
    (tests/agent/test_context_compressor_summary_continuity.py, 8 failures).
    Same transcript as the gate test, but no current_tokens — the trigger
    never fired — so the LLM must run even though the new segment is tiny.
    """
    compressor._previous_summary = _FIRST_SUMMARY
    compressor.compression_count = 1
    compressor.tail_token_budget = 2000
    messages = _handoff_messages(compressor)
    call_patch, prompts = _mock_llm(compressor, [_DELTA])
    with call_patch:
        result = compressor.compress(messages)
    assert len(prompts) == 1
    assert result != messages
    assert "Design option B" in compressor._previous_summary


def test_gate_does_not_block_first_compaction_fossil_self_heal(compressor):
    """A first compaction must fold a fossil even when the trigger fired."""
    compressor._previous_summary = None
    compressor.compression_count = 0
    compressor.tail_token_budget = 2000
    messages = _handoff_messages(compressor)
    call_patch, prompts = _mock_llm(compressor, [_DELTA])
    with call_patch:
        result = compressor.compress(messages, current_tokens=90_000)
    assert len(prompts) == 1
    assert result != messages


def test_force_bypasses_savings_gate(compressor):
    compressor._previous_summary = _FIRST_SUMMARY
    # Forced re-compression appends to the established chain, not a fossil.
    compressor.compression_count = 1
    # Same tail-budget note as the gate test above.
    compressor.tail_token_budget = 2000
    messages = _handoff_messages(compressor)
    call_patch, prompts = _mock_llm(compressor, [_DELTA])
    with call_patch:
        result = compressor.compress(messages, force=True)
    assert len(prompts) == 1
    assert result != messages
    assert compressor._last_summary_incremental is True
    assert "Design option B" in compressor._previous_summary


# --- Window lock --------------------------------------------------------------------


def test_context_length_first_resolution_is_locked():
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ) as probe:
        instance = ContextCompressor(model="test/model", quiet_mode=True, tail_mode="legacy")
        assert instance._resolve_context_length() == 100_000
        probe.return_value = 50_000
        assert instance._resolve_context_length() == 100_000
        assert probe.call_count == 1


# --- Regression: __new__-built compressors ------------------------------------
# Several old tests build a compressor with __new__ (no __init__), so the
# cache-prefix attributes are absent. The mode decision must fall back to
# the defaults instead of raising AttributeError.


def test_new_built_compressor_appends_delta_with_prefix_defaults(compressor, monkeypatch):
    monkeypatch.setattr(
        "agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None
    )
    bare = ContextCompressor.__new__(ContextCompressor)
    bare.protect_first_n = 0
    bare.protect_last_n = 2
    bare.tail_token_budget = 80
    bare.context_length = 100_000
    bare.threshold_percent = 0.50
    bare.threshold_tokens = None
    bare.summary_target_ratio = 0.20
    bare.max_summary_tokens = 10_000
    bare.quiet_mode = True
    bare.compression_count = 1
    bare.last_prompt_tokens = 0
    bare._previous_summary = _FIRST_SUMMARY
    bare._ineffective_compression_count = 0
    bare._verify_compaction_cleared_threshold = False
    bare._summary_failure_cooldown_until = 0.0
    bare.summary_model = None
    bare.model = "test/model"
    bare.provider = "test"
    bare.base_url = "http://localhost"
    bare.api_key = "test-key"
    bare.api_mode = "chat_completions"
    bare.tail_mode = "legacy"
    assert not hasattr(bare, "cache_preserve_prefix")
    call_patch, prompts = _mock_llm(bare, [_DELTA])
    with call_patch:
        result = bare._generate_summary(_NARRATIVE_TURNS_2)
    assert result is not None
    body = ContextCompressor._strip_summary_prefix(result)
    assert body.startswith(_FIRST_SUMMARY)
    assert count_summary_blocks(body) == 2
    assert "INCREMENTALLY" in prompts[0]
