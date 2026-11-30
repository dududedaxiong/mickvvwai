"""Compression-config parsing helpers for agent_init (items ①–⑥, 2026-11-30).

Facade + siblings layout (see root AGENTS.md): agent_init.py is the facade;
this sibling owns the adaptation-topic config parsing added by the
dsh-compaction-weave adaptation. Behaviour lives here, never in the facade.
The two ``compression_adaptation_*`` helpers take the facade's small parsing
callables as parameters so this module never imports the facade.
"""

from __future__ import annotations

from typing import Any, Callable, Optional


def compression_adaptation_settings_kwargs(
    cfg: dict[str, Any],
    cfg_flag: Callable[[dict[str, Any], str, bool], bool],
    parse_config_int: Callable[[Any, int], int],
) -> dict[str, Any]:
    """①–⑥ adaptation kwargs for CompressionSettings; defaults MUST match DEFAULT_CONFIG."""
    return {
        # Requirement audit gates (agent/compression_audit.py); defaults MUST
        # match DEFAULT_CONFIG.
        "audit_enabled": cfg_flag(cfg, "audit_enabled", True),
        "audit_coverage_threshold": float(cfg.get("audit_coverage_threshold", 0.6)),
        "audit_block_on_loss": cfg_flag(cfg, "audit_block_on_loss", True),
        "audit_provenance_block": cfg_flag(cfg, "audit_provenance_block", True),
        "audit_exhaustion_policy": str(cfg.get("audit_exhaustion_policy", "fallback")).strip().lower(),
        "audit_coverage_scope": str(cfg.get("audit_coverage_scope", "recent")).strip().lower(),
        "audit_retry_count": max(0, parse_config_int(cfg.get("audit_retry_count", 2), 2)),
        "audit_retry_delay_ms": max(0, parse_config_int(cfg.get("audit_retry_delay_ms", 1000), 1000)),
        # Cache-friendly prefix gates (agent/compression_prefix.py);
        # defaults MUST match DEFAULT_CONFIG.
        "cache_preserve_prefix": cfg_flag(cfg, "cache_preserve_prefix", True),
        "cache_max_checkpoints": max(1, parse_config_int(cfg.get("cache_max_checkpoints", 4), 4)),
        "cache_min_savings_tokens": max(0, parse_config_int(cfg.get("cache_min_savings_tokens", 4096), 4096)),
        # Summary output cap (agent/compression_output_cap.py, item ⑤);
        # defaults MUST match DEFAULT_CONFIG.
        "summary_max_tokens": max(1, parse_config_int(cfg.get("summary_max_tokens", 8192), 8192)),
        "summary_input_ratio": min(
            1.0, max(0.05, float(cfg.get("summary_input_ratio", 0.85) or 0.85))
        ),
        "summary_input_max_bytes": max(0, parse_config_int(cfg.get("summary_input_max_bytes", 2097152), 2097152)),
        # Zero-cost folding (agent/compression_folding.py, item ⑥);
        # defaults MUST match DEFAULT_CONFIG.
        "fold_enabled": cfg_flag(cfg, "fold_enabled", True),
        "fold_threshold_chars": max(0, parse_config_int(cfg.get("fold_threshold_chars", 2000), 2000)),
        "fold_head_chars": max(0, parse_config_int(cfg.get("fold_head_chars", 200), 200)),
        "fold_tail_chars": max(0, parse_config_int(cfg.get("fold_tail_chars", 200), 200)),
        "fold_keep_recent_tools": max(0, parse_config_int(cfg.get("fold_keep_recent_tools", 4), 4)),
    }


def compression_adaptation_compressor_kwargs(cs: Any) -> dict[str, Any]:
    """①–⑥ adaptation kwargs passed to ContextCompressor; must match DEFAULT_CONFIG."""
    return {
        # Requirement audit gates (agent/compression_audit.py).
        "audit_enabled": cs.audit_enabled,
        "audit_coverage_threshold": cs.audit_coverage_threshold,
        "audit_block_on_loss": cs.audit_block_on_loss,
        "audit_provenance_block": cs.audit_provenance_block,
        "audit_exhaustion_policy": cs.audit_exhaustion_policy,
        "audit_coverage_scope": cs.audit_coverage_scope,
        "audit_retry_count": cs.audit_retry_count,
        "audit_retry_delay_ms": cs.audit_retry_delay_ms,
        # Cache-friendly prefix gates (agent/compression_prefix.py).
        "cache_preserve_prefix": cs.cache_preserve_prefix,
        "cache_max_checkpoints": cs.cache_max_checkpoints,
        "cache_min_savings_tokens": cs.cache_min_savings_tokens,
        # Summary output cap (agent/compression_output_cap.py, item ⑤).
        "summary_max_tokens": cs.summary_max_tokens,
        "summary_input_ratio": cs.summary_input_ratio,
        "summary_input_max_bytes": cs.summary_input_max_bytes,
        # Zero-cost folding (agent/compression_folding.py, item ⑥).
        "fold_enabled": cs.fold_enabled,
        "fold_threshold_chars": cs.fold_threshold_chars,
        "fold_head_chars": cs.fold_head_chars,
        "fold_tail_chars": cs.fold_tail_chars,
        "fold_keep_recent_tools": cs.fold_keep_recent_tools,
    }


def _refuse_checkpoint_required_on_codex_app_server(
    checkpoint_required: bool, api_mode: Optional[str]
) -> None:
    """Fail closed at init: the codex app-server compacts its own thread without a truthful
    pre-compaction boundary (default "native" mode), so a required checkpoint can't be
    guaranteed — the compress_context() guard alone cannot cover native turns."""
    if checkpoint_required and api_mode == "codex_app_server":
        raise RuntimeError(
            "BLOCKED_MISSING_PREREQUISITE: compression.checkpoint_required "
            "is incompatible with the codex_app_server API mode: the codex "
            "agent compacts its own thread without a truthful pre-compaction "
            "transcript boundary, so a required pre-compress checkpoint "
            "cannot be guaranteed. Disable compression.checkpoint_required "
            "or use a non-app-server API mode."
        )
