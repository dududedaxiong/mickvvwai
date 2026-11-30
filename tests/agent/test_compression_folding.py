"""Zero-cost folding first + retry/circuit-breaker (item ⑥, weave microcompact).

Covers the deterministic folding that runs before any model summary call:

* Pass A (``fold_duplicate_reads``) — an older ``read_file`` of a file that
  was read again becomes a one-line stub naming the newer message; the
  newest full copy survives; non-read tools, different paths, and
  below-threshold bodies are untouched.
* Pass B (``mask_oversized_tool_results``) — oversized successful tool
  outputs in the tail are masked to head/tail; the newest four stay
  verbatim; the pending round is spared; skill_view, failed/refused, and
  already-stubbed results are skipped. Plain-text "Error ..." prose is
  maskable — only a parsed ``error`` / ``success: false`` payload counts
  as failed (mirrors ``_result_failure_suffix``).
* Wiring — ``compress()`` Phase 1 folds duplicate reads before the summary
  call, and ``_prune_old_tool_results`` masks oversized tail outputs.
* Cooldown ladder — timeout failures walk 60 → 180 → 300 → 900 seconds.
* Breaker — two ineffective verdicts do NOT trip; the third does; after the
  recovery window one probation probe is granted (count drops to threshold
  − 1) and an ineffective probe re-trips the guard on the very next verdict.
* Timeout classification — a timeout failure arms the first (60s) cooldown
  rung via ``_on_summary_failure``.
"""

import json
from unittest.mock import patch

import pytest

import agent.context_compressor as module
from agent.compression_folding import (
    FoldingConfig,
    fold_duplicate_reads,
    mask_oversized_tool_results,
)
from agent.context_compressor import (
    ContextCompressor,
    _next_timeout_cooldown,
)


def _compressor(threshold_tokens: int = 10_000, **kwargs) -> ContextCompressor:
    init_kwargs = dict(
        model="test-model",
        threshold_percent=0.75,
        protect_first_n=3,
        protect_last_n=20,
        quiet_mode=True,
        config_context_length=40960,
        provider="test",
    )
    init_kwargs.update(kwargs)
    cc = ContextCompressor(**init_kwargs)
    cc.threshold_tokens = threshold_tokens
    return cc


def _read_exchange(call_id: str, path: str, body: str):
    return [
        {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function",
                                              "function": {"name": "read_file",
                                                           "arguments": json.dumps({"path": path})}}]},
        {"role": "tool", "tool_call_id": call_id, "content": body},
    ]


def _tool_exchange(call_id: str, name: str, content: str, args: str = "{}"):
    return [
        {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function",
                                              "function": {"name": name, "arguments": args}}]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def _tool_calls_by_id(messages):
    """Mirror ``context_compressor._tool_calls_by_id``: id -> (name, arguments)."""
    calls = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            calls[tc.get("id")] = (fn.get("name", "unknown"), fn.get("arguments"))
    return calls


class TestFoldDuplicateReads:
    def test_older_read_becomes_stub_naming_newer_message(self):
        old_body = "SENTINEL-OLD-BODY " + "x" * 3000
        new_body = "SENTINEL-NEW-BODY " + "y" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "read it"},
            *_read_exchange("c1", "src/app.py", old_body),
            {"role": "user", "content": "read it again"},
            *_read_exchange("c2", "src/app.py", new_body),
            {"role": "user", "content": "done"},
        ]
        folded, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 1
        assert "SENTINEL-OLD-BODY" not in folded[3]["content"]
        assert "superseded by a later read" in folded[3]["content"]
        assert "src/app.py" in folded[3]["content"]
        # The stub names the newer message index (message 6 holds the new read).
        assert "message #6" in folded[3]["content"]
        # The newest full copy survives untouched.
        assert folded[6]["content"] == new_body

    def test_below_threshold_duplicate_not_folded(self):
        messages = [
            {"role": "system", "content": "sys"},
            *_read_exchange("c1", "src/app.py", "small body"),
            *_read_exchange("c2", "src/app.py", "small body again"),
        ]
        _, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 0
        assert messages[2]["content"] == "small body"

    def test_different_paths_not_folded(self):
        body = "z" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            *_read_exchange("c1", "src/a.py", body),
            *_read_exchange("c2", "src/b.py", body),
        ]
        _, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 0

    def test_non_read_tool_not_folded(self):
        body = "w" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            *_tool_exchange("c1", "run_command", body, args=json.dumps({"cmd": "ls"})),
            *_tool_exchange("c2", "run_command", body, args=json.dumps({"cmd": "ls"})),
        ]
        _, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 0

    def test_failed_read_not_folded(self):
        failed = json.dumps({"success": False, "error": "not found", "data": "q" * 3000})
        messages = [
            {"role": "system", "content": "sys"},
            *_read_exchange("c1", "src/app.py", failed),
            *_read_exchange("c2", "src/app.py", "good " + "r" * 3000),
        ]
        folded, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 0
        assert folded[2]["content"] == failed

    def test_already_folded_body_not_refolded(self):
        stub = "[folded duplicate read of src/app.py (3000 chars) — see message 9]"
        messages = [
            {"role": "system", "content": "sys"},
            *_read_exchange("c1", "src/app.py", stub),
            *_read_exchange("c2", "src/app.py", "fresh " + "s" * 3000),
        ]
        _, count = fold_duplicate_reads(messages, _tool_calls_by_id(messages))
        assert count == 0


class TestMaskOversizedToolResults:
    def test_oversized_output_masked_to_head_and_tail(self):
        body = "HEAD-MARKER " + "a" * 2500 + "MID-SENTINEL " + "b" * 2500 + " TAIL-MARKER"
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "run it"},
            *_tool_exchange("c1", "run_command", body),
            {"role": "user", "content": "done"},
        ]
        masked, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages),
            config=FoldingConfig(keep_recent_tools=0),
        )
        assert count == 1
        content = masked[3]["content"]
        assert "HEAD-MARKER" in content
        assert "TAIL-MARKER" in content
        assert "MID-SENTINEL" not in content
        assert "folded: head/tail kept" in content and "chars omitted" in content
        assert len(content) < len(body)

    def test_newest_four_stay_verbatim(self):
        bodies = [f"BODY-{i} " + str(i) * 3000 for i in range(5)]
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
        for i, body in enumerate(bodies):
            messages.extend(_tool_exchange(f"c{i}", "run_command", body))
        messages.append({"role": "user", "content": "done"})
        masked, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages), config=FoldingConfig(),
        )
        assert count == 1
        # Only the oldest is masked; the newest four are verbatim.
        assert masked[3]["content"] != bodies[0]
        assert "folded: head/tail kept" in masked[3]["content"]
        for i in range(1, 5):
            assert masked[2 + i * 2 + 1]["content"] == bodies[i]

    def test_pending_round_spared(self):
        old_body = "OLD-BIG " + "p" * 3000
        pending_body = "PENDING-BIG " + "q" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
            *_tool_exchange("c1", "run_command", old_body),
            {"role": "user", "content": "again"},
            *_tool_exchange("c2", "run_command", pending_body),
        ]
        masked, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages),
            config=FoldingConfig(keep_recent_tools=0),
            # The trailing tool result is the pending round the model has not
            # answered yet (compressor passes _spared_pending_tool_round).
            spared=range(5, 7),
        )
        assert count == 1
        assert "folded: head/tail kept" in masked[3]["content"]
        # The result of the last assistant tool_calls (the live round) is spared.
        assert masked[6]["content"] == pending_body

    def test_skill_view_never_masked(self):
        body = "SKILL-BIG " + "v" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            *_tool_exchange("c1", "skill_view", body),
        ]
        _, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages), config=FoldingConfig(keep_recent_tools=0),
        )
        assert count == 0
        assert messages[2]["content"] == body

    def test_failed_payload_not_masked(self):
        failed = json.dumps({"success": False, "error": "boom", "data": "f" * 5000})
        messages = [
            {"role": "system", "content": "sys"},
            *_tool_exchange("c1", "run_command", failed),
        ]
        masked, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages), config=FoldingConfig(keep_recent_tools=0),
        )
        assert count == 0
        assert masked[2]["content"] == failed

    def test_plain_text_error_prose_is_maskable(self):
        # Only a parsed error/success:false payload counts as failed;
        # "Error ..." prose is an ordinary successful output.
        body = "Error: something went wrong\n" + "e" * 5000
        messages = [
            {"role": "system", "content": "sys"},
            *_tool_exchange("c1", "run_command", body),
        ]
        masked, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages), config=FoldingConfig(keep_recent_tools=0),
        )
        assert count == 1
        assert "Error: something went wrong" in masked[2]["content"]

    def test_disabled_config_masks_nothing(self):
        body = "d" * 3000
        messages = [
            {"role": "system", "content": "sys"},
            *_tool_exchange("c1", "run_command", body),
        ]
        _, count = mask_oversized_tool_results(
            messages, _tool_calls_by_id(messages),
            config=FoldingConfig(enabled=False, keep_recent_tools=0),
        )
        assert count == 0
        assert messages[2]["content"] == body


class TestPruneWiring:
    def test_prune_masks_oversized_tail_output(self):
        body = "TAIL-HEAD " + "t" * 2500 + "TAIL-MID " + "u" * 2500 + " TAIL-END"
        # keep_recent_tools=0: otherwise the single result is protected as
        # one of the newest four and masking never engages.
        cc = _compressor(fold_keep_recent_tools=0)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "run it"},
            *_tool_exchange("c1", "run_command", body),
            {"role": "assistant", "content": "Current step finished"},
        ]
        pruned, count = cc._prune_old_tool_results(messages, protect_tail_count=2)
        assert count >= 1
        assert "TAIL-MID" not in pruned[3]["content"]
        assert "TAIL-HEAD" in pruned[3]["content"]
        assert "TAIL-END" in pruned[3]["content"]

    def test_prune_with_folding_disabled_leaves_tail_verbatim(self):
        body = "KEEP-ME " + "k" * 5000
        cc = _compressor(fold_enabled=False)
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "run it"},
            *_tool_exchange("c1", "run_command", body),
            {"role": "assistant", "content": "Current step finished"},
        ]
        pruned, _ = cc._prune_old_tool_results(messages, protect_tail_count=2)
        assert pruned[3]["content"] == body


class TestCompressFoldsBeforeSummary:
    def test_duplicate_read_folded_out_of_summary_prompt(self, monkeypatch):
        old_body = "COMPRESS-OLD-SENTINEL " + "o" * 3000
        new_body = "COMPRESS-NEW-BODY " + "n" * 3000
        messages = [
            {"role": "system", "content": "Test fixture"},
            {"role": "user", "content": "Implement the task"},
            *_read_exchange("c1", "src/app.py", old_body),
            *_read_exchange("c2", "src/app.py", new_body),
        ]
        for i in range(12):
            messages.extend([{"role": "assistant", "content": f"Finished step {i}"},
                             {"role": "user", "content": f"Continue step {i}"}])
        messages.append({"role": "assistant", "content": "Current step finished"})
        requests = []

        def summarize(**kwargs):
            requests.append(kwargs)
            return {"choices": [{"message": {"content": "## Progress\nWork is in progress."},
                                 "finish_reason": "stop"}]}

        monkeypatch.setattr(module, "call_llm", summarize)
        # protect_first_n=1 so the duplicate reads land inside the
        # compressible window (with the default 3 they sit in the protected
        # head and never reach the summary prompt at all).
        cc = _compressor(protect_first_n=1)
        cc.compress(messages, force=True)
        assert requests, "exercise the public compression path, not a no-op window"
        dispatched = json.dumps(requests[0])
        assert "superseded by a later read" in dispatched
        assert "COMPRESS-OLD-SENTINEL" not in dispatched
        assert "COMPRESS-NEW-BODY" in dispatched


class TestCooldownLadder:
    def test_timeout_ladder_walks_60_180_300_900_then_clamps(self):
        cc = _compressor()
        assert [_next_timeout_cooldown(cc) for _ in range(5)] == [60, 180, 300, 900, 900]

    def test_truncation_counter_is_separate(self):
        cc = _compressor()
        assert _next_timeout_cooldown(cc, "_consecutive_truncation_failures") == 60
        assert _next_timeout_cooldown(cc) == 60
        assert _next_timeout_cooldown(cc, "_consecutive_truncation_failures") == 180

    def test_timeout_failure_arms_first_rung_cooldown(self):
        cc = _compressor()
        import time

        cc._on_summary_failure(TimeoutError("request timed out"), [], None, "")
        assert cc._consecutive_timeout_failures == 1
        remaining = cc._summary_failure_cooldown_until - time.monotonic()
        assert 55.0 <= remaining <= 60.0
        cc._on_summary_failure(TimeoutError("request timed out"), [], None, "")
        assert cc._consecutive_timeout_failures == 2
        remaining = cc._summary_failure_cooldown_until - time.monotonic()
        assert 175.0 <= remaining <= 180.0


class TestBreakerThresholdThree:
    def test_two_strikes_do_not_trip(self):
        cc = _compressor()
        cc._record_ineffective_compression_verdict(2)
        assert cc._tripped() is False
        assert cc.should_compress(cc.threshold_tokens + 1) is True

    def test_third_strike_trips(self):
        cc = _compressor()
        cc._record_ineffective_compression_verdict(3)
        assert cc._tripped() is True
        assert cc.should_compress(cc.threshold_tokens + 1) is False

    def test_probation_probe_then_re_trip_on_next_verdict(self):
        cc = _compressor()
        cc._record_ineffective_compression_verdict(3)
        base = 1000.0
        with patch("agent.context_compressor.time.time", return_value=base):
            assert cc.should_compress(cc.threshold_tokens + 1) is False
        with patch(
            "agent.context_compressor.time.time",
            return_value=base + cc._ANTI_THRASH_RECOVERY_SECONDS + 1,
        ):
            assert cc.should_compress(cc.threshold_tokens + 1) is True
        # The probe drops the count to threshold − 1 (2 strikes).
        assert cc._ineffective_compression_count == 2
        # One more ineffective verdict re-trips the guard immediately.
        cc.record_completed_compaction(used_fallback=True)
        cc.update_from_response({"prompt_tokens": cc.threshold_tokens + 1})
        assert cc._ineffective_compression_count == 3
        assert cc.should_compress(cc.threshold_tokens + 1) is False
