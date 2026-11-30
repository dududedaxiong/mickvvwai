"""Recovery pointers in lean summaries must teach the session_search discovery shape.

Contract: ``session_search(query=X, session_id=Y)`` never runs the query — the
tool's ``_dispatch`` routes any non-empty ``session_id`` (without an
``around_message_id`` anchor) to the read shape, which returns the session's
active rows and ignores ``query`` entirely. The archived detail a recovery
pointer promises would never come back. Both pointers — the demoted-tool stub
(``_lean_recovery_stub``) and the ``## Context Recovery`` footer
(``_build_recovery_footer``) — must therefore teach the discovery shape
(``query`` only, no ``session_id``), with ``role_filter='tool'`` for tool
output (discovery defaults to user/assistant rows only).
"""

from unittest.mock import patch

from agent.context_compressor import (
    ContextCompressor,
    _build_recovery_footer,
    _lean_recovery_stub,
)


def test_lean_recovery_stub_uses_discovery_shape():
    stub = _lean_recovery_stub("read_file", 12_345, "sess-abc")
    assert "session_search(query='...', role_filter='tool')" in stub
    assert "session_id=" not in stub
    assert "read_file output demoted at compaction" in stub
    assert "12,345 chars preserved in session history" in stub


def test_lean_recovery_stub_without_session_has_no_hint():
    stub = _lean_recovery_stub("read_file", 12_345, "")
    assert "Recover with" not in stub
    assert "session_search" not in stub


def test_recovery_footer_uses_discovery_shape():
    footer = _build_recovery_footer("sess-abc", 42)
    assert "session_search(query='<keywords>')" in footer
    assert "session_id=" not in footer
    assert "role_filter='tool'" in footer
    # Audit anchor sentence (compression_audit._RECOVERY_FOOTER_COUNT_RE) kept verbatim.
    assert (
        "The 42 compacted message(s) remain fully preserved in session history."
        in footer
    )


def test_recovery_footer_empty_without_session():
    assert _build_recovery_footer("", 42) == ""


def _mk_lean_compressor():
    with patch(
        "agent.context_compressor.get_model_context_length", return_value=100_000
    ):
        c = ContextCompressor(
            model="test/model",
            threshold_percent=0.85,
            protect_first_n=2,
            protect_last_n=2,
            quiet_mode=True,
            tail_mode="lean",
        )
        _ = c.context_length
    c._session_id = "sess-lean-pointer"
    return c


def test_demoted_tail_stub_teaches_discovery_shape():
    c = _mk_lean_compressor()
    messages = []
    for i in range(10):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append(
            {
                "role": "tool",
                "tool_name": "read_file",
                "content": "x" * 2_000,
            }
        )
    demoted = c._demote_stale_tail_tools(messages, tail_start=0)
    stubs = [
        m["content"] for m in demoted if "demoted at compaction" in m.get("content", "")
    ]
    assert stubs, "expected at least one demoted tail tool result"
    for stub in stubs:
        assert "session_search(query='...', role_filter='tool')" in stub
        assert "session_id=" not in stub
