"""Which LLM service the recruiting pipeline calls, and its daily call cap.

`RECRUITING_LLM_PROVIDER` picks the service for every LLM step in job-tracker
and comms-migration:

  anthropic  the Anthropic API, billed per token to ANTHROPIC_API_KEY
  cursor     Grok through a Cursor plan's allowance, using CURSOR_API_KEY

Unset means `DEFAULT_PROVIDER`. Each step's model can still be overridden with
its own variable (`JOB_TRACKER_LLM_MODEL`, `JOB_TRACKER_APPLY_MODEL`,
`JOB_TRACKER_REPLY_MODEL`, `COMMS_CLASSIFIER_LLM_MODEL`).

`RECRUITING_LLM_DAILY_CALL_CAP` (default 400, 0 turns it off) refuses further
calls once the shared call log shows that many in the last 24 hours, from
either repo and either provider. A normal day is under 50 calls and a full
re-draft of every open card is about 220. The cap exists because a loop on
2026-11-06 made 8,744 reply-draft calls in one day, and on the Anthropic API
every call is billed.

comms-migration loads this file by path, so it must import nothing from the
`job_tracker` package at module level.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_PROVIDER = "anthropic"
PROVIDERS = ("anthropic", "cursor")

_PROVIDER_ENV = "RECRUITING_LLM_PROVIDER"
_CAP_ENV = "RECRUITING_LLM_DAILY_CALL_CAP"
DEFAULT_DAILY_CALL_CAP = 400

_KEY_ENVS = {
    "anthropic": "ANTHROPIC_API_KEY",  # pragma: allowlist secret
    "cursor": "CURSOR_API_KEY",  # pragma: allowlist secret
}

# The models each step used on the Anthropic API before 2026-11-19. Reply
# drafts are back on Sonnet 5 (Shawn's choice, 2026-12-05); they ran on
# Opus 4.8 from 2026-11-05 to 2026-11-19.
_ANTHROPIC_MODELS = {
    "extract": "claude-haiku-4-5",
    "apply": "claude-sonnet-5",
    "reply": "claude-sonnet-5",
}
_GROK_MODEL = "grok-4.7"


class LLMProviderError(RuntimeError):
    """The configured provider cannot be used, or the daily call cap is reached."""


def provider() -> str:
    """The configured provider name, lower-cased. `client` rejects unknown names."""
    return (os.environ.get(_PROVIDER_ENV) or DEFAULT_PROVIDER).strip().lower()


def key_env() -> str:
    """Name of the environment variable holding the active provider's key."""
    return _KEY_ENVS.get(provider(), _KEY_ENVS["anthropic"])


def default_model(role: str) -> str:
    """Default model for a step role: `extract`, `apply` or `reply`."""
    if provider() == "cursor":
        return _GROK_MODEL
    return _ANTHROPIC_MODELS[role]


def call_log_path() -> Path:
    """`<workspace root>/var/llm-calls.jsonl`, or `LLM_CALL_LOG` when set."""
    override = os.environ.get("LLM_CALL_LOG")
    if override:
        return Path(override)
    root = os.environ.get("RECRUITING_AUTOMATION_WORKSPACE_ROOT")
    workspace = Path(root) if root else Path(__file__).resolve().parents[4]
    return workspace / "var" / "llm-calls.jsonl"


def daily_call_cap() -> int:
    """Calls allowed per rolling 24 hours. 0 means no cap."""
    raw = (os.environ.get(_CAP_ENV) or "").strip()
    if not raw:
        return DEFAULT_DAILY_CALL_CAP
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_DAILY_CALL_CAP


class _CallWindow:
    """Timestamps of the last 24 hours of logged calls, read incrementally.

    The first count reads the whole log. Later counts read only the bytes
    appended since, so checking before every call stays cheap.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._offset = 0
        self._stamps: deque[datetime] = deque()

    def count(self, path: Path, now: datetime) -> int:
        with self._lock:
            try:
                size = path.stat().st_size
            except OSError:
                return 0
            if path != self._path or size < self._offset:
                self._path, self._offset = path, 0
                self._stamps.clear()
            cutoff = now - timedelta(hours=24)
            if size > self._offset:
                with path.open("rb") as f:
                    f.seek(self._offset)
                    chunk = f.read(size - self._offset)
                # A line still being written by another process is left for the next read.
                complete = chunk.rfind(b"\n") + 1
                self._offset += complete
                for line in chunk[:complete].splitlines():
                    stamp = _timestamp(line)
                    if stamp is not None and stamp >= cutoff:
                        self._stamps.append(stamp)
            while self._stamps and self._stamps[0] < cutoff:
                self._stamps.popleft()
            return len(self._stamps)


def _timestamp(line: bytes) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(json.loads(line)["ts"])
    except (ValueError, KeyError, TypeError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


_WINDOW = _CallWindow()


def calls_in_last_24h(path: Path | None = None, now: datetime | None = None) -> int:
    """Calls in the shared log during the 24 hours before `now`."""
    return _WINDOW.count(path or call_log_path(), now or datetime.now(timezone.utc))


def _check(model: str) -> None:
    cap = daily_call_cap()
    if cap:
        made = calls_in_last_24h()
        if made >= cap:
            raise LLMProviderError(
                f"Daily LLM call cap reached: {made} calls in the last 24 hours (cap {cap}). "
                f"If that volume is expected, raise {_CAP_ENV} in the workspace .env."
            )
    if provider() == "anthropic" and str(model).lower().startswith("grok"):
        raise LLMProviderError(
            f"Model {model!r} is a Grok model but {_PROVIDER_ENV} is anthropic. "
            f"Clear the model override in .env or set {_PROVIDER_ENV}=cursor."
        )


class _Messages:
    def __init__(self, inner, error_cls: type[Exception]) -> None:
        self._inner = inner
        self._error_cls = error_cls

    def create(self, **kwargs):
        try:
            _check(kwargs.get("model", ""))
        except LLMProviderError as exc:
            raise self._error_cls(str(exc)) from exc
        return self._inner.messages.create(**kwargs)


class _Capped:
    """The provider's client with the cap and model check ahead of every call."""

    def __init__(self, inner, error_cls: type[Exception]) -> None:
        self.messages = _Messages(inner, error_cls)


def _anthropic_client(timeout_s: float):
    import anthropic

    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()  # pragma: allowlist secret
    if not api_key:
        raise LLMProviderError("ANTHROPIC_API_KEY is not set. Add it to the workspace .env (see .env.example).")
    return anthropic.Anthropic(api_key=api_key, timeout=timeout_s)  # pragma: allowlist secret


def _cursor_module():
    try:
        from job_tracker.pipeline import cursor_llm

        return cursor_llm
    except ImportError:
        import importlib.util

        path = Path(__file__).resolve().with_name("cursor_llm.py")
        spec = importlib.util.spec_from_file_location("recruiting_cursor_llm", path)
        if spec is None or spec.loader is None:
            raise LLMProviderError(f"Cursor Grok client not found at {path}") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def client(*, timeout_s: float = 120.0, error_cls: type[Exception] = LLMProviderError):
    """A client whose `.messages.create(...)` goes to the configured provider.

    Every failure to set it up, and a reached daily cap, is raised as
    `error_cls` so each caller keeps its own error handling.
    """
    name = provider()
    try:
        if name == "anthropic":
            inner = _anthropic_client(timeout_s)
        elif name == "cursor":
            module = _cursor_module()
            try:
                inner = module.CursorMessages(timeout_s=timeout_s)
            except module.CursorLLMError as exc:
                raise LLMProviderError(str(exc)) from exc
        else:
            raise LLMProviderError(f"{_PROVIDER_ENV}={name!r} is not one of: {', '.join(PROVIDERS)}.")
    except LLMProviderError as exc:
        if error_cls is LLMProviderError:
            raise
        raise error_cls(str(exc)) from exc
    return _Capped(inner, error_cls)
