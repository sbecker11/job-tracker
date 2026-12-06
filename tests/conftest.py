import pytest


@pytest.fixture(autouse=True)
def _isolated_llm_call_log(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_CALL_LOG", str(tmp_path / "llm-calls.jsonl"))
    monkeypatch.setenv("JOB_TRACKER_LLM_REPLY", "0")


@pytest.fixture(autouse=True)
def _pinned_llm_provider(monkeypatch):
    """Tests do not depend on the developer's .env or on the default provider."""
    monkeypatch.setenv("RECRUITING_LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("RECRUITING_LLM_DAILY_CALL_CAP", raising=False)
