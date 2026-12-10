"""Tests for scripts/spike_cursor_grok.py.

The script lists Cursor's Grok models and times two real prompts. Here the
model listing and the client are both fakes, so no key is read and nothing
leaves the machine.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_tracker.pipeline.cursor_llm import GROK_HIGH_FAST, CursorLLMError

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "spike_cursor_grok.py"
_MODULE_NAME = "scrllm_spike_cursor_grok"


def _load():
    saved_path = list(sys.path)
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    assert spec.loader is not None
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path  # the script puts src/ on sys.path at import
    return module


script = _load()


class _FakeClient:
    """Stands in for `CursorMessages`: records each `.messages.create` call."""

    instances: list["_FakeClient"] = []

    def __init__(self):
        self.calls: list[dict] = []
        self.messages = self
        _FakeClient.instances.append(self)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = "pong" if len(self.calls) == 1 else '{"verdict": "pass",\n"match_pct": 0}' + "x" * 200
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=11 * len(self.calls), output_tokens=3),
        )


@pytest.fixture(autouse=True)
def _no_real_cursor(monkeypatch):
    """Any path that reaches the real listing or client fails the test."""

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("the real Cursor SDK was reached")

    monkeypatch.setattr(script, "list_grok_model_ids", _unexpected)
    monkeypatch.setattr(script, "CursorMessages", _unexpected)
    _FakeClient.instances.clear()


def test_listing_error_is_printed_and_exits_2(monkeypatch, capsys):
    def boom():
        raise CursorLLMError("CURSOR_API_KEY is not set")

    monkeypatch.setattr(script, "list_grok_model_ids", boom)

    rc = script.main()

    captured = capsys.readouterr()
    assert rc == 2
    assert "CURSOR_API_KEY is not set" in captured.err
    assert captured.out == ""


def test_pinned_model_missing_from_the_catalog_exits_3_without_a_prompt(monkeypatch, capsys):
    # Only a variant line and another model: the bare pinned id is not offered.
    monkeypatch.setattr(script, "list_grok_model_ids", lambda: [f"{GROK_HIGH_FAST} [Fast]", "grok-other"])

    rc = script.main()

    captured = capsys.readouterr()
    assert rc == 3
    assert "grok models:" in captured.out
    assert f"  {GROK_HIGH_FAST} [Fast]" in captured.out
    assert "confirmed" not in captured.out
    assert f"NOT in the catalog: {GROK_HIGH_FAST}" in captured.err
    assert _FakeClient.instances == []


def test_confirmed_model_runs_both_prompts_and_prints_timings(monkeypatch, capsys):
    monkeypatch.setattr(script, "list_grok_model_ids", lambda: [GROK_HIGH_FAST, f"{GROK_HIGH_FAST} [Fast]"])
    monkeypatch.setattr(script, "CursorMessages", _FakeClient)
    ticks = iter([100.0, 101.5, 200.0, 204.5])
    monkeypatch.setattr(script, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    rc = script.main()

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.err == ""
    assert f"confirmed: {GROK_HIGH_FAST}" in captured.out

    (client,) = _FakeClient.instances
    short, long = client.calls
    assert short["model"] == GROK_HIGH_FAST and long["model"] == GROK_HIGH_FAST
    assert short["max_tokens"] == 16 and long["max_tokens"] == 64
    assert short["system"] == "Follow the user request exactly."
    assert short["messages"] == [{"role": "user", "content": "Reply with only the word pong."}]
    assert long["messages"][0]["content"].count("role ") == 800

    lines = captured.out.splitlines()
    assert "classify: 1.5s  11 in / 3 out  'pong'" in lines
    evaluate_line = next(line for line in lines if line.startswith("evaluate: "))
    assert evaluate_line.startswith("evaluate: 4.5s  22 in / 3 out  ")
    # The reply is flattened to one line and cut to 120 characters.
    shown = evaluate_line.split("  ", 2)[2]
    assert shown.startswith("'{\"verdict\": \"pass\", \"match_pct\": 0}xxx")
    assert len(shown) == 120 + 2
