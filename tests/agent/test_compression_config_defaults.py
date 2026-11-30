"""A failed config load hands ``_parse_compression_config`` ``{}``; every key must fall back to
DEFAULT_CONFIG, and an explicit ``threshold_tokens: null`` must stay the ratio-only opt-out."""

from types import SimpleNamespace

import pytest

from agent.agent_init import _parse_compression_config
from hermes_cli.config import DEFAULT_CONFIG


def _agent():
    return SimpleNamespace(model="m", provider="openrouter", api_mode="chat_completions", quiet_mode=True)


@pytest.mark.parametrize(
    ("agent_cfg", "expected"),
    [
        ({}, DEFAULT_CONFIG["compression"]["threshold_tokens"]),  # config-load failure → shipped default
        ({"compression": {"threshold_tokens": None}}, None),  # explicit null → ratio-only opt-out
    ],
)
def test_threshold_tokens_default_and_null_opt_out(agent_cfg, expected):
    cs = _parse_compression_config(_agent(), agent_cfg)
    assert cs.threshold_tokens == expected
    assert cs.threshold == DEFAULT_CONFIG["compression"]["threshold"]


def test_summary_output_cap_defaults_match_default_config():
    # Item ⑤: every new key falls back to DEFAULT_CONFIG on a failed load.
    cs = _parse_compression_config(_agent(), {})
    assert cs.summary_max_tokens == DEFAULT_CONFIG["compression"]["summary_max_tokens"]
    assert cs.summary_input_ratio == DEFAULT_CONFIG["compression"]["summary_input_ratio"]
    assert cs.summary_input_max_bytes == DEFAULT_CONFIG["compression"]["summary_input_max_bytes"]


def test_summary_output_cap_explicit_values_flow_through():
    cs = _parse_compression_config(
        _agent(),
        {"compression": {"summary_max_tokens": 4096, "summary_input_ratio": 0.5, "summary_input_max_bytes": 0}},
    )
    assert cs.summary_max_tokens == 4096
    assert cs.summary_input_ratio == 0.5
    assert cs.summary_input_max_bytes == 0


def test_folding_defaults_match_default_config():
    # Item ⑥: every new key falls back to DEFAULT_CONFIG on a failed load.
    cs = _parse_compression_config(_agent(), {})
    assert cs.fold_enabled == DEFAULT_CONFIG["compression"]["fold_enabled"]
    assert cs.fold_threshold_chars == DEFAULT_CONFIG["compression"]["fold_threshold_chars"]
    assert cs.fold_head_chars == DEFAULT_CONFIG["compression"]["fold_head_chars"]
    assert cs.fold_tail_chars == DEFAULT_CONFIG["compression"]["fold_tail_chars"]
    assert cs.fold_keep_recent_tools == DEFAULT_CONFIG["compression"]["fold_keep_recent_tools"]


def test_folding_explicit_values_flow_through():
    cs = _parse_compression_config(
        _agent(),
        {"compression": {"fold_enabled": False, "fold_threshold_chars": 500,
                         "fold_head_chars": 50, "fold_tail_chars": 50,
                         "fold_keep_recent_tools": 1}},
    )
    assert cs.fold_enabled is False
    assert cs.fold_threshold_chars == 500
    assert cs.fold_head_chars == 50
    assert cs.fold_tail_chars == 50
    assert cs.fold_keep_recent_tools == 1
