"""The Grok adapter's edges: model pinning, failed and timed-out runs, the
cancel sweep, prompt text assembly and the model listing.

The Cursor SDK's Agent and Cursor classes are replaced with fakes. No test
starts a real agent or uses a real key.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline import cursor_llm
from job_tracker.pipeline.cursor_llm import (
    GROK_FAST_RATES,
    GROK_HIGH_FAST,
    CursorLLMError,
    CursorMessages,
    _as_text,
    _cancel_local_runs,
    _compose,
    _message_text,
    api_key,
    grok_rates,
    grok_selection,
    list_grok_model_ids,
    require_grok,
)

FAKE_KEY = "cursor_fake_key_for_tests"  # pragma: allowlist secret


def _client() -> CursorMessages:
    return CursorMessages(api_key_value=FAKE_KEY)


def _ask(client: CursorMessages, **overrides):
    args = {
        "model": GROK_HIGH_FAST,
        "max_tokens": 16,
        "system": "Return JSON",
        "messages": [{"role": "user", "content": "hello"}],
    }
    args.update(overrides)
    return client.messages.create(**args)


# --- model pinning -----------------------------------------------------------


@pytest.mark.parametrize("name", ["auto", "Auto-Smart", "gpt-9", "gemini-pro", "composer-2", "claude-opus-9"])
def test_named_non_grok_models_are_refused(name):
    with pytest.raises(CursorLLMError, match="Refusing model"):
        require_grok(name)


def test_unknown_model_family_is_refused_even_without_a_blocked_word():
    with pytest.raises(CursorLLMError, match="Refusing model 'llama-3'"):
        require_grok("llama-3")


def test_explicit_grok_ids_pass_through_trimmed():
    assert require_grok("  grok-3-mini ") == "grok-3-mini"


def test_api_key_reads_and_trims_the_environment(monkeypatch):
    monkeypatch.setenv("CURSOR_API_KEY", f"  {FAKE_KEY}  ")
    assert api_key() == FAKE_KEY
    assert CursorMessages()._api_key == FAKE_KEY


def test_api_key_blank_is_an_error(monkeypatch):
    monkeypatch.setenv("CURSOR_API_KEY", "   ")
    with pytest.raises(CursorLLMError, match="CURSOR_API_KEY is not set"):
        api_key()


def test_grok_47_presets_select_the_catalog_id_with_high_fast_params():
    for name in (GROK_HIGH_FAST, "grok-4.7-high-fast", ""):
        selection = grok_selection(name)
        assert selection.id == GROK_HIGH_FAST
        assert {p.id: p.value for p in selection.params} == {
            "context": "256k",
            "reasoning_effort": "high",
            "fast": "true",
        }


def test_other_grok_ids_are_selected_as_named_without_preset_params():
    selection = grok_selection("grok-3-mini")
    assert selection.id == "grok-3-mini"
    assert not selection.params


def test_grok_rates_are_known_only_for_grok_47():
    assert grok_rates(GROK_HIGH_FAST) == GROK_FAST_RATES
    assert grok_rates("grok-4.7-high-fast") == GROK_FAST_RATES
    assert grok_rates("grok-3-mini") is None


# --- create(): results, failures, cleanup ------------------------------------


def test_failed_run_raises_with_the_agents_error_message(monkeypatch):
    seen = {}

    def prompt(_message, options=None):
        seen["cwd"] = options.local.cwd
        return SimpleNamespace(status="error", error_message="quota exhausted", result="")

    monkeypatch.setattr(cursor_llm, "Agent", SimpleNamespace(prompt=prompt))
    with pytest.raises(CursorLLMError, match="Grok agent ended with quota exhausted"):
        _ask(_client())
    assert not Path(seen["cwd"]).exists()


def test_failed_run_without_a_message_reports_the_status(monkeypatch):
    monkeypatch.setattr(
        cursor_llm,
        "Agent",
        SimpleNamespace(prompt=lambda _m, _o=None: SimpleNamespace(status="cancelled", result="")),
    )
    with pytest.raises(CursorLLMError, match="Grok agent ended with cancelled"):
        _ask(_client())


def test_result_without_status_or_usage_maps_to_empty_text_and_zero_tokens(monkeypatch):
    monkeypatch.setattr(cursor_llm, "Agent", SimpleNamespace(prompt=lambda _m, _o=None: SimpleNamespace()))
    response = _ask(_client())
    assert response.content[0].text == ""
    assert (
        response.usage.input_tokens,
        response.usage.output_tokens,
        response.usage.cache_read_input_tokens,
        response.usage.cache_creation_input_tokens,
    ) == (0, 0, 0, 0)


def test_completed_status_is_accepted(monkeypatch):
    monkeypatch.setattr(
        cursor_llm,
        "Agent",
        SimpleNamespace(prompt=lambda _m, _o=None: SimpleNamespace(status="completed", result="done")),
    )
    assert _ask(_client()).content[0].text == "done"


def test_prompt_error_is_raised_to_the_caller_and_the_workdir_is_removed(monkeypatch):
    seen = {}

    def prompt(_message, options=None):
        seen["cwd"] = options.local.cwd
        assert Path(seen["cwd"]).is_dir()
        raise ValueError("sdk blew up")

    monkeypatch.setattr(cursor_llm, "Agent", SimpleNamespace(prompt=prompt))
    with pytest.raises(ValueError, match="sdk blew up"):
        _ask(_client())
    assert not Path(seen["cwd"]).exists()


def test_refused_model_never_reaches_the_agent(monkeypatch):
    called = []
    monkeypatch.setattr(cursor_llm, "Agent", SimpleNamespace(prompt=lambda *_a, **_k: called.append(1)))
    with pytest.raises(CursorLLMError, match="only Grok"):
        _ask(_client(), model="claude-sonnet-9")
    assert called == []


class _Run:
    def __init__(self, status, *, fail=False):
        self.status = status
        self.fail = fail
        self.cancelled = False

    def cancel(self):
        if self.fail:
            raise RuntimeError("cannot cancel")
        self.cancelled = True


def test_run_past_the_deadline_is_cancelled_and_reported(monkeypatch):
    release = threading.Event()
    stuck = _Run("running")
    seen = {}

    class _Agent:
        @staticmethod
        def prompt(_message, _options=None):
            release.wait(5)
            return SimpleNamespace(status="finished", result="too late")

        @staticmethod
        def list(query):
            seen["list"] = query
            return SimpleNamespace(items=[SimpleNamespace(agent_id="agent-1")])

        @staticmethod
        def list_runs(agent_id, *, cwd):
            seen["list_runs"] = (agent_id, cwd)
            return SimpleNamespace(items=[stuck])

    monkeypatch.setattr(cursor_llm, "Agent", _Agent)
    client = CursorMessages(api_key_value=FAKE_KEY, timeout_s=0.01)
    try:
        with pytest.raises(CursorLLMError, match="Grok agent exceeded 0s"):
            _ask(client)
    finally:
        release.set()
    assert stuck.cancelled is True
    assert seen["list"]["runtime"] == "local"
    assert seen["list"]["apiKey"] == FAKE_KEY
    assert seen["list_runs"] == ("agent-1", seen["list"]["cwd"])


# --- the cancel sweep --------------------------------------------------------


def test_cancel_sweep_only_stops_runs_that_are_still_going(monkeypatch):
    running = _Run("running")
    queued = _Run("")
    done = [_Run(s) for s in ("finished", "completed", "error", "cancelled", "canceled")]
    stubborn = _Run("running", fail=True)
    asked = []

    class _Agent:
        @staticmethod
        def list(_query):
            return SimpleNamespace(
                items=[
                    SimpleNamespace(agent_id="", id=""),
                    SimpleNamespace(agent_id="", id="by-id"),
                    SimpleNamespace(agent_id="broken"),
                    SimpleNamespace(agent_id="agent-1"),
                ]
            )

        @staticmethod
        def list_runs(agent_id, *, cwd):
            asked.append(agent_id)
            if agent_id == "broken":
                raise RuntimeError("no runs for you")
            if agent_id == "by-id":
                return SimpleNamespace(items=None)
            return SimpleNamespace(items=[stubborn, *done, running, queued])

    monkeypatch.setattr(cursor_llm, "Agent", _Agent)
    _cancel_local_runs("unused-workdir", FAKE_KEY)

    assert asked == ["by-id", "broken", "agent-1"]
    assert running.cancelled is True
    assert queued.cancelled is True
    assert [r.cancelled for r in done] == [False] * 5
    assert stubborn.cancelled is False


def test_cancel_sweep_gives_up_quietly_when_listing_fails(monkeypatch):
    def boom(_query):
        raise RuntimeError("listing unavailable")

    monkeypatch.setattr(cursor_llm, "Agent", SimpleNamespace(list=boom))
    assert _cancel_local_runs("unused-workdir", FAKE_KEY) is None


def test_production_uses_the_sdk_agent_when_no_stub_is_set(monkeypatch):
    import cursor_sdk

    fake_sdk_agent = SimpleNamespace(prompt=lambda *_a, **_k: None)
    monkeypatch.setattr(cursor_llm, "Agent", None)
    monkeypatch.setattr(cursor_sdk, "Agent", fake_sdk_agent)
    assert cursor_llm._agent_cls() is fake_sdk_agent


# --- prompt text -------------------------------------------------------------


def test_compose_holds_the_token_limit_system_text_and_user_text():
    prompt = _compose([{"type": "text", "text": "Rule one"}, "Rule two"], "the question", 99)
    assert "Keep the answer within 99 tokens." in prompt
    assert "SYSTEM INSTRUCTIONS:\nRule one\nRule two\n\nUSER:\nthe question" in prompt


def test_message_text_reads_dicts_objects_and_empty_lists():
    assert _message_text([]) == ""
    assert _message_text(None) == ""
    assert _message_text([{"role": "user", "content": "from a dict"}]) == "from a dict"
    assert _message_text([SimpleNamespace(content="from an object")]) == "from an object"


def test_as_text_joins_blocks_of_every_shape():
    blocks = ["plain", {"text": "from dict"}, {"type": "image"}, SimpleNamespace(text="from object"), SimpleNamespace()]
    assert _as_text(blocks) == "plain\nfrom dict\n\nfrom object\n"
    assert _as_text(None) == ""
    assert _as_text(42) == "42"


# --- model listing -----------------------------------------------------------


def _model(model_id, display_name, variants=()):
    return SimpleNamespace(
        id=model_id,
        display_name=display_name,
        variants=[SimpleNamespace(display_name=v) for v in variants],
    )


def test_list_grok_model_ids_keeps_grok_models_and_their_named_variants(monkeypatch):
    import cursor_sdk

    seen = {}

    def list_models(*, api_key):
        seen["key"] = api_key
        return [
            _model("grok-4.7", "Grok 4.7", ["High Fast", "  ", "Standard"]),
            _model("other-model", "Some Other Model", ["Fast"]),
            _model("xai-fast", "Grok Code", []),
        ]

    monkeypatch.setattr(cursor_sdk, "Cursor", SimpleNamespace(models=SimpleNamespace(list=list_models)))
    assert list_grok_model_ids(FAKE_KEY) == [
        "grok-4.7",
        "grok-4.7 [High Fast]",
        "grok-4.7 [Standard]",
        "xai-fast",
    ]
    assert seen["key"] == FAKE_KEY


def test_list_grok_model_ids_falls_back_to_the_environment_key(monkeypatch):
    import cursor_sdk

    seen = {}

    def list_models(*, api_key):
        seen["key"] = api_key
        return []

    monkeypatch.setenv("CURSOR_API_KEY", FAKE_KEY)
    monkeypatch.setattr(cursor_sdk, "Cursor", SimpleNamespace(models=SimpleNamespace(list=list_models)))
    assert list_grok_model_ids() == []
    assert seen["key"] == FAKE_KEY
