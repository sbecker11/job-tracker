import json
from datetime import datetime, timedelta, timezone

import pytest

from job_tracker.pipeline import llm_apply, llm_extract, llm_provider


class _Inner:
    def __init__(self):
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return "sent"


def _log(path, *ages_h, tail=""):
    now = datetime.now(timezone.utc)
    with path.open("a") as f:
        for age in ages_h:
            f.write(json.dumps({"ts": (now - timedelta(hours=age)).isoformat(timespec="seconds"), "step": "x"}) + "\n")
        f.write(tail)


def test_provider_picks_the_key_and_each_steps_default_model(monkeypatch):
    assert llm_provider.provider() == "anthropic"
    assert llm_provider.key_env() == "ANTHROPIC_API_KEY"
    assert [llm_provider.default_model(r) for r in ("extract", "apply", "reply")] == [
        "claude-haiku-4-5",
        "claude-sonnet-5",
        "claude-sonnet-5",
    ]

    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", " Cursor ")
    assert llm_provider.provider() == "cursor"
    assert llm_provider.key_env() == "CURSOR_API_KEY"
    assert {llm_provider.default_model(r) for r in ("extract", "apply", "reply")} == {"grok-4.7"}

    monkeypatch.delenv("RECRUITING_LLM_PROVIDER")
    assert llm_provider.provider() == llm_provider.DEFAULT_PROVIDER


def test_client_is_the_anthropic_sdk_when_the_key_is_set(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")  # pragma: allowlist secret
    client = llm_provider.client(timeout_s=5)
    assert type(client.messages._inner).__name__ == "Anthropic"


def test_setup_failures_are_raised_as_the_callers_error(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(llm_apply.LLMApplyError, match="ANTHROPIC_API_KEY"):
        llm_apply._client()
    with pytest.raises(llm_provider.LLMProviderError, match="ANTHROPIC_API_KEY"):
        llm_provider.client()

    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", "cursor")
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    with pytest.raises(llm_extract.LLMExtractionError, match="CURSOR_API_KEY"):
        llm_extract._client()

    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", "openai")
    with pytest.raises(llm_apply.LLMApplyError, match="not one of: anthropic, cursor"):
        llm_apply._client()


def test_daily_cap_counts_only_the_last_24_hours_and_stops_the_call(monkeypatch):
    path = llm_provider.call_log_path()
    _log(path, 30, 25, 23, 1, 0)
    assert llm_provider.calls_in_last_24h() == 3

    inner = _Inner()
    capped = llm_provider._Capped(inner, llm_apply.LLMApplyError)
    monkeypatch.setenv("RECRUITING_LLM_DAILY_CALL_CAP", "4")
    assert capped.messages.create(model="claude-sonnet-5", max_tokens=1) == "sent"

    _log(path, 0)
    with pytest.raises(llm_apply.LLMApplyError, match=r"Daily LLM call cap reached: 4 calls .*\(cap 4\)"):
        capped.messages.create(model="claude-sonnet-5", max_tokens=1)
    assert len(inner.calls) == 1

    monkeypatch.setenv("RECRUITING_LLM_DAILY_CALL_CAP", "0")
    assert capped.messages.create(model="claude-sonnet-5", max_tokens=1) == "sent"


def test_cap_defaults_to_400_and_ignores_a_bad_value(monkeypatch):
    assert llm_provider.daily_call_cap() == 400
    monkeypatch.setenv("RECRUITING_LLM_DAILY_CALL_CAP", "lots")
    assert llm_provider.daily_call_cap() == 400
    monkeypatch.setenv("RECRUITING_LLM_DAILY_CALL_CAP", "25")
    assert llm_provider.daily_call_cap() == 25


def test_call_window_reads_appended_lines_and_skips_junk_and_half_written_lines():
    path = llm_provider.call_log_path()
    assert llm_provider.calls_in_last_24h() == 0  # no log yet
    _log(path, 2, 1, tail="not json\n" + '{"ts": "2026-')
    assert llm_provider.calls_in_last_24h() == 2
    _log(path, tail='12-01T00:00:00+00:00"}\n')  # the half-written line completes, and is old
    _log(path, 0)
    assert llm_provider.calls_in_last_24h() == 3
    path.write_text("")  # a rotated or truncated log starts the window over
    assert llm_provider.calls_in_last_24h() == 0


def test_a_grok_model_is_refused_on_the_anthropic_provider(monkeypatch):
    inner = _Inner()
    capped = llm_provider._Capped(inner, llm_extract.LLMExtractionError)
    with pytest.raises(llm_extract.LLMExtractionError, match="Grok model but RECRUITING_LLM_PROVIDER is anthropic"):
        capped.messages.create(model="grok-4.7", max_tokens=1)
    assert inner.calls == []

    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", "cursor")
    assert capped.messages.create(model="grok-4.7", max_tokens=1) == "sent"


def test_claude_prices_include_the_cache_read_rate():
    million = 1_000_000
    assert llm_apply._cost_usd("claude-haiku-4-5", million, million, million) == pytest.approx(1.00 + 5.00 + 0.10)
    assert llm_apply._cost_usd("claude-sonnet-5", million, million, million) == pytest.approx(2.00 + 10.00 + 0.20)
    assert llm_apply._cost_usd("grok-4.7", million, million, million) == pytest.approx(4.00 + 12.00 + 1.00)
    assert llm_apply._cost_usd("some-unknown-model", million, million) is None
