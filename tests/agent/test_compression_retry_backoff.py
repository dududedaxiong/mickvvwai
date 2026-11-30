"""Auxiliary same-provider transient retry: backoff schedule + status set (item ⑥).

The retry loop itself predates this item (PR #16587); item ⑥ aligns it with
weave: exponential backoff ``min(30s, 1s × 2^(n-1))`` (was capped at 8s),
and the transient set gains 425 (Too Early). 429 deliberately stays OUT of
the set: a 429 is a rate limit, and the recovery path rotates credentials
on it — a same-provider retry would re-hit the same exhausted quota instead
of rotating. (Design §7.2 said "fill the gaps" with 429; the code evidence
below is why 429 is excluded.)

``time.sleep`` is patched with a recorder — no real sleeping (HX013).
"""

from unittest.mock import MagicMock, patch

import pytest

from agent.auxiliary_client import call_llm
from agent.auxiliary_client_retry import _is_transient_transport_error


def _patches(client):
    return (
        patch(
            "agent.auxiliary_client._resolve_task_provider_model",
            return_value=("openrouter", "some-model", None, None, None),
        ),
        patch(
            "agent.auxiliary_client._get_cached_client",
            return_value=(client, "some-model"),
        ),
        patch(
            "agent.auxiliary_client._validate_llm_response",
            side_effect=lambda resp, _task, **_kw: resp,
        ),
    )


def _client_with(side_effect):
    client = MagicMock()
    client.base_url = "https://openrouter.ai/api/v1"
    client.chat.completions.create.side_effect = side_effect
    return client


class _Err503(Exception):
    status_code = 503


class _Err425(Exception):
    status_code = 425


class _Err429(Exception):
    status_code = 429


class _Err401(Exception):
    status_code = 401


class TestTransientRetryBackoff:
    def test_503_twice_then_success_retries_with_1s_2s_backoff(self):
        client = _client_with([_Err503("unavailable"), _Err503("unavailable"), {"ok": True}])
        sleeps = []
        p1, p2, p3 = _patches(client)
        with (
            p1, p2, p3,
            patch("agent.auxiliary_client.time.sleep", side_effect=sleeps.append),
        ):
            result = call_llm(task="compression", messages=[{"role": "user", "content": "hi"}])
        assert result == {"ok": True}
        assert client.chat.completions.create.call_count == 3
        assert sleeps == [1.0, 2.0]

    def test_backoff_caps_at_30s(self):
        client = _client_with([_Err503("unavailable")] * 8)
        sleeps = []
        p1, p2, p3 = _patches(client)
        with (
            p1, p2, p3,
            patch("agent.auxiliary_client._transient_retry_count", return_value=6),
            patch("agent.auxiliary_client.time.sleep", side_effect=sleeps.append),
            pytest.raises(_Err503),
        ):
            call_llm(task="compression", messages=[{"role": "user", "content": "hi"}])
        assert client.chat.completions.create.call_count == 7
        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]

    def test_425_is_transient_and_retried(self):
        client = _client_with([_Err425("too early"), {"ok": True}])
        sleeps = []
        p1, p2, p3 = _patches(client)
        with (
            p1, p2, p3,
            patch("agent.auxiliary_client.time.sleep", side_effect=sleeps.append),
        ):
            result = call_llm(task="compression", messages=[{"role": "user", "content": "hi"}])
        assert result == {"ok": True}
        assert client.chat.completions.create.call_count == 2
        assert sleeps == [1.0]

    def test_429_is_not_same_provider_retried(self):
        client = _client_with(_Err429("rate limited"))
        sleeps = []
        p1, p2, p3 = _patches(client)
        with (
            p1, p2, p3,
            patch("agent.auxiliary_client.time.sleep", side_effect=sleeps.append),
            pytest.raises(_Err429),
        ):
            call_llm(task="compression", messages=[{"role": "user", "content": "hi"}])
        # The transient retry loop never fires on a rate limit (no backoff
        # sleeps); the recovery ladder still runs its fallback chain, which
        # is separate machinery — it re-raises the primary error here.
        assert sleeps == []

    def test_401_is_not_same_provider_retried(self):
        client = _client_with(_Err401("invalid token"))
        p1, p2, p3 = _patches(client)
        with p1, p2, p3, pytest.raises(_Err401):
            call_llm(task="compression", messages=[{"role": "user", "content": "hi"}])
        assert client.chat.completions.create.call_count == 1


class TestTransientErrorClassification:
    def test_425_transient_429_not(self):
        assert _is_transient_transport_error(_Err425("too early")) is True
        assert _is_transient_transport_error(_Err429("rate limited")) is False
        assert _is_transient_transport_error(_Err503("unavailable")) is True
        assert _is_transient_transport_error(_Err401("invalid token")) is False
