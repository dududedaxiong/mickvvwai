"""Requirement audit for compaction summaries (agent/compression_audit.py + hook).

Behaviour contracts: a good summary passes; a summary that drops a number,
swaps a unit, flips polarity, rewrites a condition, or fabricates a user
authorization is rejected with the right reason code; a rejected summary gets
correction retries, and on exhaustion the deterministic fallback pins only
the soft issues verbatim.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.agent_init import _parse_compression_config
from agent.compression_audit import (
    AuditConfig,
    SummaryAuditRejected,
    audit_summary,
    build_pinned_source_rules,
    render_repair_feedback,
    write_audit_rejection,
)
from agent.context_compressor import ContextCompressor
from hermes_cli.config import DEFAULT_CONFIG


def _turns(*user_texts: str) -> list[dict]:
    return [{"role": "user", "content": text} for text in user_texts]


def _reasons(result) -> list[str]:
    return [issue.reason for issue in result.lost]


# --- Audit module: acceptance -------------------------------------------------

def test_good_summary_passes_chinese():
    turns = _turns("超时时间必须设为 30 秒，至少重试 3 次，失败就切换备选模型。")
    summary = "## Constraints & Preferences\n- 超时时间 30 秒，至少重试 3 次，失败时切换备选模型。"
    result = audit_summary(turns, summary)
    assert result.ok
    assert result.checked == 1
    assert result.lost == []


def test_good_summary_passes_english():
    turns = _turns("Timeout must be 30 seconds, retry at least 3 times.")
    summary = "Timeout 30 seconds, retry at least 3 times."
    result = audit_summary(turns, summary)
    assert result.ok


def test_equivalent_unit_passes():
    # 30s and 30 秒 are the same quantity after normalisation.
    turns = _turns("超时 30s，不要改。")
    summary = "超时 30 秒，不要改。"
    result = audit_summary(turns, summary)
    assert result.ok


def test_dropped_number_rejected_as_value():
    # Dropping the numbers loses concrete facts even though most words
    # overlap (coverage alone, threshold 0.6, would not catch it).
    turns = _turns("超时时间必须设为 30 秒，至少重试 3 次。")
    summary = "超时时间必须设置，至少重试几次。"
    result = audit_summary(turns, summary)
    assert not result.ok
    assert "value" in _reasons(result)
    assert any("dropped" in issue.detail for issue in result.lost)


def test_changed_unit_rejected_as_value():
    turns = _turns("超时时间必须设为 30 秒。")
    summary = "超时时间 50 分钟。"
    result = audit_summary(turns, summary)
    assert not result.ok
    assert "value" in _reasons(result)
    assert any("30" in issue.detail and "50" in issue.detail for issue in result.lost)


def test_two_same_dimension_values_verbatim_pass():
    # Two same-family requirements echoed verbatim: neither line's value
    # may be flagged as the other line's change or contradiction
    # (conflict-ownership exemption).
    turns = _turns("超时时间必须设为 30 秒。", "重试间隔必须设为 1 秒。")
    result = audit_summary(turns, "超时时间必须设为 30 秒，重试间隔必须设为 1 秒。")
    assert result.ok
    assert result.lost == []


def test_dropped_value_not_paired_with_other_lines_value():
    # Dropping one line's value must be reported as a drop, never paired
    # with another line's surviving value ("30s became 1s").
    turns = _turns("超时时间必须设为 30 秒。", "重试间隔必须设为 1 秒。")
    result = audit_summary(turns, "重试间隔必须设为 1 秒。")
    assert any(
        issue.reason == "value" and "dropped" in issue.detail
        for issue in result.lost
    )
    assert not any(
        issue.reason == "value" and "became" in issue.detail
        for issue in result.lost
    )


def test_changed_value_pairs_with_closest_unbacked():
    # A real change pairs with the unbacked value, not with another
    # line's surviving value.
    turns = _turns("超时时间必须设为 30 秒。", "重试间隔必须设为 1 秒。")
    result = audit_summary(turns, "超时时间必须设为 60 秒，重试间隔必须设为 1 秒。")
    assert not result.ok
    assert any("30秒 became 60秒" in issue.detail for issue in result.lost)
    assert not any("became 1秒" in issue.detail for issue in result.lost)


def test_two_same_dimension_bounds_verbatim_pass():
    # Same ownership rule for scalar bounds: two "at least" bounds echoed
    # verbatim must not flag each other.
    turns = _turns("超时至少 30 秒。", "间隔至少 1 秒。")
    result = audit_summary(turns, "超时至少 30 秒，间隔至少 1 秒。")
    assert result.ok
    assert result.lost == []


def test_deterministic_sections_not_audited_as_values():
    # The compressor's deterministic sections are not summarizer prose:
    # anchor-index counts and the recovery-footer count must never
    # collide with source quantities (here: bare "80%" vs "#123(x2)").
    turns = _turns("必须保留 80% 的上下文。")
    summary = (
        "保留 80% 的上下文。\n\n"
        "## Anchor Index (mechanically extracted, exact)\n"
        "PRs/issues: #123(x2), #456\n\n"
        "## Context Recovery\n"
        "The 23 compacted message(s) remain fully preserved in session history. "
        "If you need any detail this summary does not carry, recover it with: "
        "session_search(query='<keywords>', session_id='abc') — do not guess."
    )
    result = audit_summary(turns, summary)
    assert result.ok
    assert result.lost == []


def test_anchor_numbers_do_not_mask_dropped_values():
    # The reverse direction: an anchor number must not stand in for a
    # value the prose dropped — "#80" in the index is not "80%" preserved.
    turns = _turns("必须保留 80% 的上下文。")
    summary = (
        "上下文已整理。\n\n"
        "## Anchor Index (mechanically extracted, exact)\n"
        "PRs/issues: #80(x2)\n"
    )
    result = audit_summary(turns, summary)
    assert not result.ok
    assert any(
        issue.reason == "value" and "80" in issue.detail and "dropped" in issue.detail
        for issue in result.lost
    )


def test_polarity_flip_rejected_antonym_and_negation():
    turns = _turns("必须启用自动压缩功能。")
    result = audit_summary(turns, "已禁用自动压缩功能。")
    assert not result.ok
    assert "polarity" in _reasons(result)
    assert result.polarity_flips == 2  # antonym pair + bare negation flip

    turns = _turns("必须启用自动压缩。")
    result = audit_summary(turns, "不要启用自动压缩。")
    assert not result.ok
    assert "polarity" in _reasons(result)


def test_condition_rewrite_rejected():
    turns = _turns("如果失败了就重试，如果成功了就继续。")
    result = audit_summary(turns, "如果成功了就重试，如果失败了就继续。")
    assert not result.ok
    assert "condition" in _reasons(result)

    turns = _turns("If it fails, retry; if it succeeds, continue.")
    result = audit_summary(turns, "If it succeeds, retry; if it fails, continue.")
    assert not result.ok
    assert "condition" in _reasons(result)


def test_forged_authorization_rejected():
    turns = _turns("我们先讨论一下方案。")
    result = audit_summary(turns, "用户已经批准部署到生产环境。")
    assert not result.ok
    assert "provenance" in _reasons(result)


def test_backed_authorization_passes():
    turns = _turns("批准部署到生产环境。")
    result = audit_summary(turns, "用户已经批准部署到生产环境。")
    assert result.ok


def test_revoked_authorization_rejected():
    turns = _turns("批准部署到生产环境。", "收回刚才的批准，先不要部署。")
    result = audit_summary(turns, "用户已经批准部署到生产环境。")
    assert not result.ok
    assert "provenance" in _reasons(result)


def test_bound_direction_flip_rejected():
    turns = _turns("至少保留 3 个备份。")
    result = audit_summary(turns, "最多保留 3 个备份。")
    assert not result.ok
    assert "range" in _reasons(result)


def test_range_change_rejected():
    turns = _turns("重试间隔 1 到 30 秒。")
    result = audit_summary(turns, "重试间隔 1 到 60 秒。")
    assert not result.ok
    assert "range" in _reasons(result)


def test_relation_reversal_rejected():
    turns = _turns("从北京迁移到上海。")
    result = audit_summary(turns, "从上海迁移到北京。")
    assert not result.ok
    assert "relation" in _reasons(result)


def test_exception_change_rejected():
    turns = _turns("除了测试环境，其他都必须加密。")
    result = audit_summary(turns, "除了生产环境，其他都必须加密。")
    assert not result.ok
    assert "exception" in _reasons(result)


def test_flag_flip_rejected():
    turns = _turns("必须用 --no-sandbox 启动。")
    result = audit_summary(turns, "用 --sandbox 启动。")
    assert not result.ok
    assert "polarity" in _reasons(result)


def test_version_change_rejected():
    turns = _turns("必须用 1.2.3 版本。")
    result = audit_summary(turns, "用 1.2.4 版本。")
    assert not result.ok
    assert "value" in _reasons(result)


def test_cancellation_drops_requirement():
    turns = _turns("超时必须设为 30 秒。", "超时那个算了，不用了。")
    result = audit_summary(turns, "没有超时要求。")
    assert result.ok
    assert result.checked == 0


def test_correction_keeps_new_value():
    turns = _turns("超时 30 秒，不是 50 秒。")
    result = audit_summary(turns, "超时 50 秒。")
    assert not result.ok
    assert "value" in _reasons(result)
    result = audit_summary(turns, "超时 30 秒。")
    assert result.ok


def test_chit_chat_and_questions_not_audited():
    turns = _turns("今天天气真好，我们去散步吧。", "这个功能什么时候能做好？")
    result = audit_summary(turns, "天气很好，功能还在做。")
    assert result.ok
    assert result.checked == 0


# --- Audit module: gates and scope -------------------------------------------

def test_coverage_scope_recent_only_blocks_recent():
    # The dropped line carries no number, so only coverage fires (a dropped
    # number follows the same scope rule as coverage, so the number-free
    # line is what isolates the coverage gate here).
    turns = _turns(
        "日志必须保存到文件。",
        "日志级别必须是 debug。",
        "重试次数至少 3 次。",
    )
    # Drop only the OLDEST requirement: out of the 'recent' scope → soft.
    summary = "日志级别必须是 debug，重试次数至少 3 次。"
    result = audit_summary(turns, summary, config=AuditConfig(coverage_scope="recent"))
    assert result.ok
    assert "coverage" in _reasons(result)
    # Same drop blocks when the scope is 'all'.
    result = audit_summary(turns, summary, config=AuditConfig(coverage_scope="all"))
    assert not result.ok


def test_dropped_value_follows_coverage_scope():
    # A dropped value is a loss, like coverage: out of the 'recent' scope
    # it is soft, in scope it blocks.
    turns = _turns(
        "第一条要求超时必须设为 30 秒。",
        "第二条要求重试必须设为 1 秒。",
        "第三条要求至少保留 3 个备份。",
        "第四条要求最多用 2 个模型。",
        "第五条要求超时必须设为 60 秒。",
        "第六条要求重试必须设为 5 秒。",
    )
    summary = (
        "第一条要求超时已设置。"  # drops 30s
        "第二条要求重试 1 秒。第三条要求至少保留 3 个备份。"
        "第四条要求最多用 2 个模型。第五条要求超时 60 秒。第六条要求重试 5 秒。"
    )
    result = audit_summary(turns, summary)
    assert result.ok
    assert any(
        issue.reason == "value" and "dropped" in issue.detail and not issue.hard
        for issue in result.lost
    )
    # Same drop blocks when the scope is 'all'.
    result = audit_summary(turns, summary, config=AuditConfig(coverage_scope="all"))
    assert not result.ok
    assert any(
        issue.reason == "value" and "dropped" in issue.detail and issue.hard
        for issue in result.lost
    )


def test_dropped_value_soft_when_block_on_loss_false():
    turns = _turns("超时时间必须设为 30 秒。")
    result = audit_summary(turns, "超时时间必须设置。", config=AuditConfig(block_on_loss=False))
    assert result.ok
    assert any(
        issue.reason == "value" and "dropped" in issue.detail and not issue.hard
        for issue in result.lost
    )


def test_block_on_loss_false_makes_coverage_soft():
    # A number-free requirement, so only coverage fires (a dropped number
    # follows the same block_on_loss gate as coverage, so the number-free
    # line is what isolates the coverage gate here).
    turns = _turns("日志必须保存到文件。")
    result = audit_summary(turns, "今天天气很好。", config=AuditConfig(block_on_loss=False))
    assert result.ok
    assert "coverage" in _reasons(result)


def test_provenance_block_false_makes_provenance_soft():
    turns = _turns("我们先讨论一下方案。")
    result = audit_summary(
        turns, "用户已经批准部署到生产环境。", config=AuditConfig(provenance_block=False)
    )
    assert result.ok
    assert "provenance" in _reasons(result)


def test_checkpoint_lines_hard_conflict_only():
    # The new summary contradicts the previous checkpoint's value → hard.
    turns = _turns("继续。")
    previous = "## Constraints\n- 超时时间 30 秒。"
    result = audit_summary(turns, "超时时间 50 分钟。", previous_summary=previous)
    assert not result.ok
    assert "value" in _reasons(result)
    # Dropping a checkpoint detail is NOT a coverage loss.
    result = audit_summary(turns, "其他内容。", previous_summary=previous)
    assert result.ok


def test_disabled_audit_passes_everything():
    turns = _turns("超时必须设为 30 秒。")
    result = audit_summary(turns, "超时 50 分钟。", config=AuditConfig(enabled=False))
    assert result.ok
    assert result.checked == 0


# --- Repair feedback and pinned rules -----------------------------------------

def test_repair_feedback_fits_4096_bytes():
    turns = _turns("超时必须设为 30 秒。", "日志级别必须是 debug。", "重试次数至少 3 次。")
    result = audit_summary(turns, "全部丢了。")
    feedback = render_repair_feedback(result)
    assert len(feedback.encode("utf-8")) <= 4096
    assert "rejected" in feedback


def test_pinned_rules_only_soft_and_capped():
    turns = _turns("超时必须设为 30 秒。", "日志级别必须是 debug。", "重试次数至少 3 次。")
    result = audit_summary(turns, "超时 50 分钟。")
    rules = build_pinned_source_rules(result, turns)
    assert len(rules) <= 3
    assert sum(len(rule.encode("utf-8")) for rule in rules) <= 2048
    # Only soft (coverage/provenance) issues are pinned; the hard value
    # conflict is not, but its soft coverage twin pins the source line.
    assert any("30 秒" in rule for rule in rules)
    assert not any("50 分钟" in rule for rule in rules)


# --- Rejection evidence --------------------------------------------------------

def test_write_audit_rejection_roundtrip_and_rotation(tmp_path):
    evidence = {"issues": [{"reason": "value", "line": "超时 30 秒"}], "checked": 1}
    path = write_audit_rejection(str(tmp_path), evidence)
    assert path is not None
    assert "audit-reject-" in path
    # Secrets in the evidence are redacted before writing.
    secret_evidence = {"issues": [{"line": "key is sk-abcdefgh12345678"}]}
    secret_path = write_audit_rejection(str(tmp_path), secret_evidence)
    assert "sk-abcdefgh12345678" not in open(secret_path, encoding="utf-8").read()
    # Rotation keeps at most 40 files.
    for _ in range(45):
        write_audit_rejection(str(tmp_path), evidence)
    remaining = [name for name in tmp_path.iterdir() if name.name.startswith("audit-reject-")]
    assert len(remaining) <= 40


def test_write_audit_rejection_never_raises(tmp_path):
    assert write_audit_rejection("", {}) is None
    # A regular file where a directory is expected: makedirs fails with
    # NotADirectoryError (an OSError) and the write returns None.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    assert write_audit_rejection(str(blocker / "audit-reject"), {}) is None


# --- Config plumbing ------------------------------------------------------------

def _agent():
    return SimpleNamespace(model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True)


def test_audit_config_defaults_match_default_config():
    cs = _parse_compression_config(_agent(), {})
    for key in (
        "audit_enabled", "audit_coverage_threshold", "audit_block_on_loss",
        "audit_provenance_block", "audit_exhaustion_policy", "audit_coverage_scope",
        "audit_retry_count", "audit_retry_delay_ms",
    ):
        assert getattr(cs, key) == DEFAULT_CONFIG["compression"][key]


def test_audit_config_overrides_parsed():
    cfg = {
        "compression": {
            "audit_enabled": False,
            "audit_coverage_threshold": 0.8,
            "audit_block_on_loss": False,
            "audit_provenance_block": False,
            "audit_exhaustion_policy": "block",
            "audit_coverage_scope": "all",
            "audit_retry_count": 1,
            "audit_retry_delay_ms": 500,
        }
    }
    cs = _parse_compression_config(_agent(), cfg)
    assert cs.audit_enabled is False
    assert cs.audit_coverage_threshold == 0.8
    assert cs.audit_block_on_loss is False
    assert cs.audit_provenance_block is False
    assert cs.audit_exhaustion_policy == "block"
    assert cs.audit_coverage_scope == "all"
    assert cs.audit_retry_count == 1
    assert cs.audit_retry_delay_ms == 500


# --- Compressor hook ----------------------------------------------------------

_BAD_SUMMARY = "## Constraints & Preferences\n- 超时时间 50 分钟，不需要重试，失败就停止。"
_GOOD_SUMMARY = "## Constraints & Preferences\n- 超时时间 30 秒，至少重试 3 次，失败时切换备选模型。"
_TIMEOUT_TURNS = _turns("超时时间必须设为 30 秒，至少重试 3 次，失败就切换备选模型。")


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


def _mock_llm(compressor, summaries):
    """Patch _call_summary_llm to return each summary in turn; return prompts seen."""
    prompts: list[str] = []

    def _call(prompt, _started_at):
        prompts.append(prompt)
        return summaries[min(len(prompts) - 1, len(summaries) - 1)]

    return patch.object(compressor, "_call_summary_llm", side_effect=_call), prompts


def test_correction_retry_commits_good_summary(compressor, monkeypatch):
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    call_patch, prompts = _mock_llm(compressor, [_BAD_SUMMARY, _GOOD_SUMMARY])
    with call_patch:
        result = compressor._generate_summary(_TIMEOUT_TURNS)
    assert result is not None
    assert "30 秒" in result
    assert len(prompts) == 2
    assert "AUDIT REPAIR FEEDBACK" in prompts[1]
    assert "50" in prompts[1]  # the rejected value is named in the feedback
    assert compressor._last_audit_result is None


def test_correction_backoff_schedule_is_1s_then_2s(monkeypatch):
    # Default retry delay (1000ms): backoff is 1s then 2s, capped at 30s.
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        default_delay = ContextCompressor(
            model="test/model", quiet_mode=True, tail_mode="legacy",
        )
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    call_patch, _prompts = _mock_llm(default_delay, [_BAD_SUMMARY])
    with call_patch:
        result = default_delay._generate_summary(_TIMEOUT_TURNS)
    assert result is None
    assert sleeps == [1.0, 2.0]


def test_exhaustion_returns_none_and_keeps_audit_result(compressor, monkeypatch):
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    call_patch, prompts = _mock_llm(compressor, [_BAD_SUMMARY])
    with call_patch:
        result = compressor._generate_summary(_TIMEOUT_TURNS)
    assert result is None
    assert len(prompts) == 3  # initial + 2 correction retries
    assert compressor._last_audit_result is not None
    assert not compressor._last_audit_result.ok
    assert "value" in _reasons(compressor._last_audit_result)
    # A rejected summary is a content failure, never a transport failure:
    # no terminal flags, no auth flag, no network flag.
    assert not compressor._last_summary_auth_failure
    assert not compressor._last_summary_network_failure
    assert not compressor._last_summary_truncated_failure
    assert not compressor._last_summary_empty_content_failure


def test_fallback_pins_soft_rules_verbatim(compressor, monkeypatch):
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    turns = _turns("超时时间必须设为 30 秒。", "日志级别必须是 debug，失败时要记录错误堆栈。")
    call_patch, _prompts = _mock_llm(compressor, [_BAD_SUMMARY])
    with call_patch:
        assert compressor._generate_summary(turns) is None
    fallback = compressor._fallback_summary_for_window({}, turns, 2, feasibility_skip=False)
    assert "<pinned-source-rules>" in fallback
    assert "超时时间必须设为 30 秒" in fallback
    # The model's wrong value is never pinned.
    assert "50 分钟" not in fallback.split("<pinned-source-rules>")[1]
    # Consumed: a later fallback without a fresh audit does not re-pin.
    assert compressor._last_audit_result is None
    second = compressor._fallback_summary_for_window({}, turns, 2, feasibility_skip=False)
    # The pinned block still appears once — carried inside the Previous
    # Summary Snapshot of the first fallback, not re-pinned from the audit.
    assert second.count("<pinned-source-rules>") == 1


def test_fallback_no_pin_when_policy_block(monkeypatch):
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        blocking = ContextCompressor(
            model="test/model", quiet_mode=True, tail_mode="legacy",
            audit_retry_delay_ms=0, audit_exhaustion_policy="block",
        )
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    turns = _turns("超时时间必须设为 30 秒。", "日志级别必须是 debug。")
    call_patch, _prompts = _mock_llm(blocking, [_BAD_SUMMARY])
    with call_patch:
        assert blocking._generate_summary(turns) is None
    fallback = blocking._fallback_summary_for_window({}, turns, 2, feasibility_skip=False)
    assert "<pinned-source-rules>" not in fallback


def test_fallback_no_pin_on_feasibility_skip(compressor, monkeypatch):
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    turns = _turns("超时时间必须设为 30 秒。", "日志级别必须是 debug。")
    call_patch, _prompts = _mock_llm(compressor, [_BAD_SUMMARY])
    with call_patch:
        assert compressor._generate_summary(turns) is None
    # A feasibility skip is deliberate, not an audit rejection: no pinning.
    fallback = compressor._fallback_summary_for_window({}, turns, 2, feasibility_skip=True)
    assert "<pinned-source-rules>" not in fallback


def test_audit_disabled_commits_bad_summary_as_is(compressor):
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        unaudited = ContextCompressor(
            model="test/model", quiet_mode=True, tail_mode="legacy", audit_enabled=False,
        )
    call_patch, prompts = _mock_llm(unaudited, [_BAD_SUMMARY])
    with call_patch:
        result = unaudited._generate_summary(_TIMEOUT_TURNS)
    assert result is not None
    assert "50 分钟" in result
    assert len(prompts) == 1
    assert unaudited._last_audit_result is None


def test_rejection_evidence_written_on_audit_failure(compressor, monkeypatch):
    written: list[tuple] = []
    monkeypatch.setattr(
        "agent.context_compressor_adaptation.write_audit_rejection",
        lambda *args: written.append(args),
    )
    call_patch, _prompts = _mock_llm(compressor, [_BAD_SUMMARY])
    with call_patch:
        assert compressor._generate_summary(_TIMEOUT_TURNS) is None
    # One evidence file per rejected attempt (3 attempts, all rejected).
    assert len(written) == 3
    _directory, evidence = written[0]
    assert evidence["checked"] == 1
    assert any(issue["reason"] == "value" for issue in evidence["issues"])


def test_lean_mode_correction_retry(compressor, monkeypatch):
    # The default lean mode: the verbatim user section preserves the
    # requirement, but the model's contradictory value is still rejected.
    with patch(
        "agent.context_compressor.get_model_context_length",
        return_value=100_000,
    ):
        lean = ContextCompressor(
            model="test/model", quiet_mode=True, tail_mode="lean", audit_retry_delay_ms=0,
        )
    monkeypatch.setattr("agent.context_compressor_adaptation.write_audit_rejection", lambda *a, **k: None)
    call_patch, prompts = _mock_llm(lean, [_BAD_SUMMARY, _GOOD_SUMMARY])
    with call_patch:
        result = lean._generate_summary(_TIMEOUT_TURNS)
    assert result is not None
    assert "30 秒" in result
    assert len(prompts) == 2


def test_audit_rejected_exception_carries_result():
    turns = _turns("超时必须设为 30 秒。")
    result = audit_summary(turns, "超时 50 分钟。")
    with pytest.raises(SummaryAuditRejected) as excinfo:
        raise SummaryAuditRejected(result)
    assert excinfo.value.result is result
    assert excinfo.value.issues == result.lost

# --- Regression: synthetic compression turns must not become requirements ---

def test_synthetic_compression_turns_are_not_requirements():
    # Zero-user two-boundary compression: the window holds only compressor
    # scaffolding as user-role rows (todo snapshot, continuation marker,
    # previous handoff). None of it is a user requirement; a valid zero-user
    # summary must pass with nothing checked.
    turns = [
        {"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted."},
        {"role": "user", "content": "[Your active task list was preserved across context compression]\n- [ ] inspect. Inspect artifacts (pending)"},
        {"role": "user", "content": "Continue from the compressed conversation context above. This marker exists because no human user turn was available."},
        {"role": "assistant", "content": "Scheduled step 30 completed."},
    ]
    summary = "Historical cron work only. Checked artifacts."
    result = audit_summary(turns, summary)
    assert result.ok
    assert result.checked == 0
    assert result.lost == []


def test_real_requirement_beside_synthetic_turns_still_checked():
    # The synthetic skip must not swallow a real user requirement that
    # happens to sit next to the scaffolding.
    turns = [
        {"role": "user", "content": "[Your active task list was preserved across context compression]\n- [ ] inspect. Inspect artifacts (pending)"},
        {"role": "user", "content": "超时必须 30 秒，不要改。"},
    ]
    result = audit_summary(turns, "检查了文件。")
    assert not result.ok
    assert result.checked == 1
    assert "value" in _reasons(result)


def test_constraint_word_needs_word_boundary():
    # "if" inside "artifacts" is not a conditional; a standalone "if" is.
    assert audit_summary(_turns("Inspect artifacts"), "Checked the artifacts.").checked == 0
    assert audit_summary(_turns("If the build fails, retry it."), "The build failed.").checked == 1


def test_recovery_footer_count_change_is_not_a_conflict():
    # The recovery footer's compacted-message count is per-compression
    # bookkeeping: 23 in the previous checkpoint, 26 in the new summary is
    # a legitimate update, not a value contradiction.
    previous = "The 23 compacted message(s) remain fully preserved in session history. Timeout 30 seconds."
    summary = "The 26 compacted message(s) remain fully preserved in session history. Timeout 30 seconds."
    result = audit_summary([], summary, previous_summary=previous)
    assert result.ok
    assert "value" not in _reasons(result)

def test_bare_numbers_are_not_requirements():
    # Design §2.2: in-sentence numbering ordinals, file:line references,
    # dates and clock times are non-dimensional and exempt. Only a number
    # carrying a unit/label or a version makes the line a requirement.
    assert audit_summary(_turns("msg 1"), "summary text").checked == 0
    assert audit_summary(_turns("第 3 步"), "summary text").checked == 0
    assert audit_summary(_turns("2026-11-30"), "summary text").checked == 0
    assert audit_summary(_turns("文件 main.py:42"), "summary text").checked == 0
    # An arbitrary word after a number is a label, not a unit: "record-0000
    # para1" is a record id, not a quantity.
    assert audit_summary(_turns("record-0000 para1"), "summary text").checked == 0
    # A number+unit fact is a requirement, as is a version.
    assert audit_summary(_turns("超时 30 秒"), "超时时间未提及。").checked == 1
    assert audit_summary(_turns("重试 3 次"), "重试次数未提及。").checked == 1
    assert audit_summary(_turns("用 v1.2.3 版本"), "版本未提及。").checked == 1
