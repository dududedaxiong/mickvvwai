"""Summary output cap (item ⑤): wire cap, input quota, size gate.

Behaviour contracts: the 8192-token wire cap reaches the summary call
(including the ghostbb route, which used to drop max_tokens); a ``length``
stop halves the input and retries once on the same model; a summary larger
than the turns it replaces is corrected via the size channel and rejected
on exhaustion; small inputs are exempt from the size gate (the 2000-token
prompt-budget floor legitimately permits a summary larger than a tiny
input).
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent.auxiliary_client import _forwards_max_tokens
from agent.compression_output_cap import (
    SUMMARY_NOT_SMALLER_CODE,
    extract_summary_usage,
    render_size_repair_feedback,
    summary_exceeds_source,
    summary_input_budget_chars,
)
from agent.context_compressor import ContextCompressor


def _mock_response(content="a perfectly fine summary", finish_reason="stop"):
    resp = MagicMock()
    choice = MagicMock()
    choice.message.content = content
    choice.finish_reason = finish_reason
    resp.choices = [choice]
    return resp


def _filler_msgs(n, chars_per_msg):
    """Audit-neutral filler: plain declaratives, no constraint words, no
    numbers/units, so the audit extracts zero requirement lines."""
    word = "discussion point about the project roadmap planning session"
    body = ((word + " ") * (chars_per_msg // (len(word) + 1))).strip()
    return [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"{body} {chr(97 + i % 26)}",
        }
        for i in range(n)
    ]


def _compressor(**kwargs):
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        return ContextCompressor(model="test", quiet_mode=True, **kwargs)


# --- Sibling: input quota -----------------------------------------------------

class TestSummaryInputBudget:
    def test_formula_never_binds_against_char_cap_at_128k(self):
        # (128000 − 8192 − 8192) × 0.85 × 4 chars ≈ 379K chars >> 70K char cap.
        assert summary_input_budget_chars(
            window_tokens=128_000, output_cap_tokens=8192, input_ratio=0.85,
            input_max_bytes=2_097_152, char_cap=70_000,
        ) == 70_000

    def test_formula_binds_when_char_cap_is_large(self):
        # (64000 − 8192 − 8192) × 0.85 = 40473 tokens → 161892 chars.
        assert summary_input_budget_chars(
            window_tokens=64_000, output_cap_tokens=8192, input_ratio=0.85,
            input_max_bytes=2_097_152, char_cap=500_000,
        ) == 161_892

    def test_scale_halves_budget(self):
        assert summary_input_budget_chars(
            window_tokens=64_000, output_cap_tokens=8192, input_ratio=0.85,
            input_max_bytes=2_097_152, char_cap=500_000, scale=2,
        ) == 80_946

    def test_byte_cap_binds(self):
        # 100000 bytes // 4 = 25000 chars, tighter than char cap and formula.
        assert summary_input_budget_chars(
            window_tokens=128_000, output_cap_tokens=8192, input_ratio=0.85,
            input_max_bytes=100_000, char_cap=70_000,
        ) == 25_000

    def test_zero_byte_cap_means_no_byte_cap(self):
        assert summary_input_budget_chars(
            window_tokens=128_000, output_cap_tokens=8192, input_ratio=0.85,
            input_max_bytes=0, char_cap=70_000,
        ) == 70_000


# --- Sibling: size gate ---------------------------------------------------------

class TestSummaryExceedsSource:
    def test_small_source_exempt_template_floor(self):
        # 2000 chars ≈ 500 tokens < 2000-token budget: a larger summary is
        # legitimate here (fixed template sections outweigh tiny input).
        source = "word " * 400  # 2000 chars, 500 tokens
        summary = "word " * 800  # 4000 chars, 1000 tokens
        too_big, summary_tokens, source_tokens = summary_exceeds_source(
            summary, source, budget_tokens=2000
        )
        assert too_big is False
        assert (summary_tokens, source_tokens) == (1000, 500)

    def test_large_source_oversized_summary(self):
        source = "word " * 2400  # 12000 chars, 3000 tokens
        summary = "word " * 3200  # 16000 chars, 4000 tokens
        too_big, summary_tokens, source_tokens = summary_exceeds_source(
            summary, source, budget_tokens=2000
        )
        assert too_big is True
        assert (summary_tokens, source_tokens) == (4000, 3000)

    def test_large_source_compliant_summary(self):
        source = "word " * 2400  # 3000 tokens
        summary = "word " * 800  # 1000 tokens
        too_big, _, _ = summary_exceeds_source(summary, source, budget_tokens=2000)
        assert too_big is False

    def test_size_repair_feedback_is_bounded_json(self):
        text = render_size_repair_feedback(
            summary_tokens=4000, source_tokens=3000, budget_tokens=2000
        )
        assert len(text.encode("utf-8")) <= 4096
        payload = json.loads(text)
        assert payload["code"] == SUMMARY_NOT_SMALLER_CODE
        assert payload["summary_tokens"] == 4000
        assert payload["source_tokens"] == 3000
        assert payload["budget_tokens"] == 2000


# --- Sibling: usage extraction --------------------------------------------------

class TestExtractSummaryUsage:
    def test_dict_usage_top_level_reasoning(self):
        usage = extract_summary_usage(SimpleNamespace(
            usage={"completion_tokens": 500, "reasoning_tokens": 120}
        ))
        assert usage == {"completion_tokens": 500, "reasoning_tokens": 120}

    def test_dict_usage_reasoning_under_details(self):
        usage = extract_summary_usage(SimpleNamespace(
            usage={"completion_tokens": 500, "completion_tokens_details": {"reasoning_tokens": 80}}
        ))
        assert usage == {"completion_tokens": 500, "reasoning_tokens": 80}

    def test_object_usage(self):
        usage = extract_summary_usage(SimpleNamespace(
            usage=SimpleNamespace(
                completion_tokens=300,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=40),
            )
        ))
        assert usage == {"completion_tokens": 300, "reasoning_tokens": 40}

    def test_no_usage_is_none(self):
        assert extract_summary_usage(SimpleNamespace()) is None
        assert extract_summary_usage(SimpleNamespace(usage=None)) is None

    def test_garbage_usage_never_raises(self):
        assert extract_summary_usage(SimpleNamespace(usage="nonsense")) is None
        assert extract_summary_usage(object()) is None


# --- Aux client: max_tokens forwarding ------------------------------------------

class TestForwardsMaxTokensCompression:
    def test_ghostbb_compression_forwards(self):
        assert _forwards_max_tokens(
            "ghostbb", "ghostbb", "deepseek-v4.1-flash",
            "https://ghostbb.duckdns.org/v1", "compression",
        ) is True

    def test_ghostbb_other_task_still_drops(self):
        assert _forwards_max_tokens(
            "ghostbb", "ghostbb", "deepseek-v4.1-flash",
            "https://ghostbb.duckdns.org/v1", None,
        ) is False

    def test_openrouter_control_still_forwards(self):
        assert _forwards_max_tokens(
            "openrouter", "openrouter", "some-model",
            "https://openrouter.ai/api/v1", None,
        ) is True


# --- Compressor: wire cap --------------------------------------------------------

class TestWireCap:
    def test_default_cap_sent_on_summary_call(self):
        # The context-length patch must stay live for the whole test:
        # max_summary_tokens resolves the window lazily on first access.
        with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
            c = ContextCompressor(model="test", quiet_mode=True)
            seen: dict = {}

            def _capture(**kwargs):
                seen.update(kwargs)
                return _mock_response("complete summary", "stop")

            with patch("agent.context_compressor.call_llm", _capture):
                result = c._generate_summary(_filler_msgs(2, 60))
            assert seen["max_tokens"] == 8192
            assert result is not None
            assert "complete summary" in result
            # Prompt budget shares the cap: 5% of a 100K window, capped at 8192.
            assert c.max_summary_tokens == 5000

    def test_custom_cap_flows_through(self):
        c = _compressor(summary_max_tokens=4096)
        seen: dict = {}

        def _capture(**kwargs):
            seen.update(kwargs)
            return _mock_response("complete summary", "stop")

        with patch("agent.context_compressor.call_llm", _capture):
            c._generate_summary(_filler_msgs(2, 60))
        assert seen["max_tokens"] == 4096
        assert c.max_summary_tokens == 4096


# --- Compressor: length → halve input --------------------------------------------

class TestLengthHalving:
    def test_length_halves_input_and_retries_once(self):
        # 40 × ~1000 chars ≈ 40K chars: above the halved 35K cap, below the
        # 70K char cap, so the halved retry visibly shrinks the prompt.
        c = _compressor()
        turns = _filler_msgs(40, 1000)
        calls: list = []

        def _capture(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _mock_response("partial...", "length")
            return _mock_response("## Goal\nShort summary of the discussion.", "stop")

        with patch("agent.context_compressor.call_llm", _capture):
            result = c._generate_summary(turns)
        assert len(calls) == 2
        assert result is not None
        assert "Short summary of the discussion" in result
        assert c._summary_input_scale == 2
        prompt1 = calls[0]["messages"][0]["content"]
        prompt2 = calls[1]["messages"][0]["content"]
        assert len(prompt2) < len(prompt1) - 1000

    def test_length_twice_aborts(self):
        c = _compressor()
        with patch(
            "agent.context_compressor.call_llm",
            return_value=_mock_response("partial...", "length"),
        ) as mock_call:
            result = c._generate_summary(_filler_msgs(12, 60))
        assert result is None
        assert mock_call.call_count == 2
        assert c._summary_input_scale == 2
        assert c._last_summary_truncated_failure is True


# --- Compressor: audit × halving interplay -----------------------------------------

class TestAuditHalvingInterplay:
    def test_halved_input_summary_passes_audit_when_requirements_survive(self):
        # ①×⑤: after a `length` stop the input is halved and the summary is
        # audited. The audit requires every requirement line's quantities
        # to appear in the summary with at most one distinct value per
        # family (whole-summary value check, no scope exemption), so this
        # test keeps requirements in the surviving tail only: the halved
        # middle holds requirement-free filler, the tail's six lines (six
        # distinct families) are echoed by the summary and pass.
        # KNOWN LIMITATION (not ⑤'s to fix): requirements sitting in the
        # elided middle cannot reach the summary, so the audit rejects and
        # the compression degrades to the deterministic fallback instead
        # of succeeding — fail-safe, but the cursor does not advance. And
        # a latent ① false-positive: two same-family values (two timeouts)
        # can never pass together, halved or not (minimal repro: two time
        # requirements echoed verbatim still fail with "contradicts
        # source"). Both belong to a future audit fix, not to ⑤.
        c = _compressor(audit_retry_delay_ms=0)
        turns = _filler_msgs(40, 1000)
        requirements = [
            "超时时间必须设为 30 秒，不要改动。",
            "缓存上限必须设为 500 MB，不要改动。",
            "重试次数必须设为 7 次，不要改动。",
            "并发连接必须设为 4 个，不要改动。",
            "队列深度必须设为 64 条，不要改动。",
            "检查轮数必须设为 5 轮，不要改动。",
        ]
        for req in requirements:
            turns.append({"role": "user", "content": req})
            turns.append({"role": "assistant", "content": "收到，记下了。"})
        echo = "## Constraints\n" + "\n".join(f"- {r}" for r in requirements)
        calls: list = []

        def _capture(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _mock_response("partial...", "length")
            return _mock_response(echo, "stop")

        with patch("agent.context_compressor.call_llm", _capture):
            result = c._generate_summary(turns)
        assert len(calls) == 2
        assert result is not None
        assert "超时时间必须设为 30 秒" in result
        assert c._summary_input_scale == 2
        prompt1 = calls[0]["messages"][0]["content"]
        prompt2 = calls[1]["messages"][0]["content"]
        assert len(prompt2) < len(prompt1) - 1000
        # The tail requirements survive halving and reach the summary.
        assert all(r in prompt2 for r in requirements)


# --- Compressor: size gate --------------------------------------------------------

class TestSizeGate:
    def test_oversized_summary_corrected_then_accepted(self):
        c = _compressor(audit_retry_delay_ms=0)
        turns = _filler_msgs(40, 250)
        huge = "word " * 4000  # 20000 chars ≈ 5000 tokens > source
        small = "## Goal\nShort summary of the discussion."
        calls: list = []

        def _capture(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _mock_response(huge, "stop")
            return _mock_response(small, "stop")

        with patch("agent.context_compressor.call_llm", _capture):
            result = c._generate_summary(turns)
        assert len(calls) == 2
        assert result is not None
        assert "Short summary of the discussion" in result
        prompt2 = calls[1]["messages"][0]["content"]
        assert SUMMARY_NOT_SMALLER_CODE in prompt2

    def test_oversized_summary_exhaustion_rejects(self):
        c = _compressor(audit_retry_delay_ms=0)
        turns = _filler_msgs(40, 250)
        huge = "word " * 4000  # ≈ 5000 tokens > source
        with patch(
            "agent.context_compressor.call_llm",
            return_value=_mock_response(huge, "stop"),
        ) as mock_call:
            result = c._generate_summary(turns)
        assert result is None
        assert mock_call.call_count == 3
        assert SUMMARY_NOT_SMALLER_CODE in (c._last_summary_error or "")

    def test_small_input_summary_may_exceed_source(self):
        # Template-floor exemption at the compressor level: a 2-message
        # source is far below the 2000-token budget, so a longer summary
        # is accepted instead of tripping the size gate.
        c = _compressor()
        long_summary = "## Goal\n" + "Short summary of the discussion. " * 40
        with patch(
            "agent.context_compressor.call_llm",
            return_value=_mock_response(long_summary, "stop"),
        ) as mock_call:
            result = c._generate_summary(_filler_msgs(2, 60))
        assert result is not None
        assert mock_call.call_count == 1
