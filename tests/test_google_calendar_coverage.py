"""Google Calendar helpers, with every Google object faked.

No test here opens a browser, reads a real token or calls the Calendar API.
Credential and token paths always point under tmp_path.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from job_tracker.pipeline import google_calendar as gc


class _Creds:
    """Stands in for google.oauth2.credentials.Credentials."""

    def __init__(self, *, valid=True, expired=False, refresh_token="", label="creds"):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.label = label
        self.refreshed_with = None

    def refresh(self, request):
        self.refreshed_with = request
        self.valid = True

    def to_json(self):
        return '{"label": "%s"}' % self.label


class _Flow:
    def __init__(self, creds, seen):
        self._creds = creds
        self._seen = seen

    def run_local_server(self, port=None):
        self._seen["port"] = port
        return self._creds


class _Events:
    """`service.events().insert(...).execute()`, the shape callers chain on."""

    def __init__(self):
        self.inserted = []

    def insert(self, **kwargs):
        self.inserted.append(kwargs)
        return self

    def execute(self):
        return {"id": "evt-1", "summary": self.inserted[-1]["body"]["summary"]}


class _Service:
    def __init__(self, credentials):
        self.credentials = credentials
        self._events = _Events()

    def events(self):
        return self._events


@pytest.fixture
def google(monkeypatch):
    """Replace the three Google entry points the module imports when called."""
    import google.oauth2.credentials as oauth_credentials
    import google_auth_oauthlib.flow as oauth_flow
    import googleapiclient.discovery as discovery

    seen: dict = {"token_reads": [], "flow_reads": [], "builds": []}
    state = {"stored": None, "consented": _Creds(label="consented")}

    def from_authorized_user_file(path, scopes):
        seen["token_reads"].append((path, tuple(scopes)))
        return state["stored"]

    def from_client_secrets_file(path, scopes):
        seen["flow_reads"].append((path, tuple(scopes)))
        return _Flow(state["consented"], seen)

    def build(name, version, *, credentials, cache_discovery):
        seen["builds"].append((name, version, cache_discovery))
        return _Service(credentials)

    monkeypatch.setattr(
        oauth_credentials.Credentials, "from_authorized_user_file", staticmethod(from_authorized_user_file)
    )
    monkeypatch.setattr(
        oauth_flow.InstalledAppFlow, "from_client_secrets_file", staticmethod(from_client_secrets_file)
    )
    monkeypatch.setattr(discovery, "build", build)
    return seen, state


def _client_file(tmp_path: Path) -> Path:
    path = tmp_path / "credentials.json"
    path.write_text("{}", encoding="utf-8")
    return path


def test_template_url_carries_title_details_and_location():
    url = gc.google_calendar_template_url(
        title="Interview: Acme", details="Bring questions & notes", location="Video call"
    )
    parsed = urlparse(url)
    assert parsed.netloc == "calendar.google.com"
    assert parsed.path == "/calendar/render"
    assert parse_qs(parsed.query) == {
        "action": ["TEMPLATE"],
        "text": ["Interview: Acme"],
        "details": ["Bring questions & notes"],
        "location": ["Video call"],
    }


def test_template_url_defaults_the_title_and_omits_empty_fields():
    query = parse_qs(urlparse(gc.google_calendar_template_url(title="")).query)
    assert query == {"action": ["TEMPLATE"], "text": ["Interview"]}


def test_token_path_and_presence_follow_the_config_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    assert gc.default_calendar_token_path() == tmp_path / "token_calendar.json"
    assert gc.calendar_token_present() is False
    (tmp_path / "token_calendar.json").write_text("{}", encoding="utf-8")
    assert gc.calendar_token_present() is True


def test_service_needs_the_oauth_client_file(tmp_path: Path, google):
    seen, _state = google
    with pytest.raises(FileNotFoundError, match="OAuth client missing"):
        gc.get_calendar_service(tmp_path / "absent.json", tmp_path / "token_calendar.json")
    assert seen["builds"] == []
    assert not (tmp_path / "token_calendar.json").exists()


def test_valid_stored_token_is_used_without_consent_or_rewrite(tmp_path: Path, google):
    seen, state = google
    token = tmp_path / "token_calendar.json"
    token.write_text("stored", encoding="utf-8")
    state["stored"] = _Creds(valid=True, label="stored")

    service = gc.get_calendar_service(_client_file(tmp_path), token)

    assert service.credentials is state["stored"]
    assert seen["token_reads"] == [(str(token), gc.CALENDAR_SCOPES)]
    assert seen["flow_reads"] == []
    assert seen["builds"] == [("calendar", "v3", False)]
    assert token.read_text(encoding="utf-8") == "stored"


def test_expired_token_is_refreshed_and_saved(tmp_path: Path, google):
    seen, state = google
    token = tmp_path / "token_calendar.json"
    token.write_text("old", encoding="utf-8")
    state["stored"] = _Creds(valid=False, expired=True, refresh_token="r", label="refreshed")

    service = gc.get_calendar_service(_client_file(tmp_path), token)

    assert state["stored"].refreshed_with is not None
    assert seen["flow_reads"] == []
    assert token.read_text(encoding="utf-8") == '{"label": "refreshed"}'
    assert service.credentials is state["stored"]


def test_first_run_asks_for_consent_and_writes_the_token(tmp_path: Path, google):
    seen, state = google
    client = _client_file(tmp_path)
    token = tmp_path / "nested" / "token_calendar.json"

    service = gc.get_calendar_service(client, token)

    assert seen["token_reads"] == []
    assert seen["flow_reads"] == [(str(client), gc.CALENDAR_SCOPES)]
    assert seen["port"] == 0
    assert token.read_text(encoding="utf-8") == '{"label": "consented"}'
    assert service.credentials is state["consented"]
    created = service.events().insert(calendarId="primary", body={"summary": "Interview: Acme"}).execute()
    assert created == {"id": "evt-1", "summary": "Interview: Acme"}


def test_invalid_token_without_refresh_falls_back_to_consent(tmp_path: Path, google):
    seen, state = google
    token = tmp_path / "token_calendar.json"
    token.write_text("old", encoding="utf-8")
    state["stored"] = _Creds(valid=False, expired=True, refresh_token="", label="stale")

    service = gc.get_calendar_service(_client_file(tmp_path), token)

    assert state["stored"].refreshed_with is None
    assert len(seen["flow_reads"]) == 1
    assert service.credentials is state["consented"]
    assert token.read_text(encoding="utf-8") == '{"label": "consented"}'


def test_default_paths_come_from_the_module_helpers(tmp_path: Path, monkeypatch, google):
    seen, state = google
    client = _client_file(tmp_path)
    monkeypatch.setattr(gc, "default_credentials_path", lambda: client)
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path / "cfg")

    gc.get_calendar_service()

    assert seen["flow_reads"] == [(str(client), gc.CALENDAR_SCOPES)]
    assert (tmp_path / "cfg" / "token_calendar.json").read_text(encoding="utf-8") == '{"label": "consented"}'


_LEADS = [
    {"normalizedKey": "", "company": "Acme", "title": "Senior Data Engineer"},
    {
        "normalizedKey": "acme::senior data engineer",
        "company": "Acme",
        "title": "Senior Data Engineer",
        "recruiterEmail": "pat@example.com",
    },
    {
        "normalizedKey": "globex::platform engineer",
        "company": "Globex",
        "title": "Platform Engineer",
        "recruiterEmail": "lee@example.org",
    },
    {"normalizedKey": "initech::qa", "company": "", "title": "QA", "recruiterEmail": ""},
]


def test_event_matches_a_lead_by_attendee_email():
    key = gc.match_event_to_lead_keys(summary="Intro call", attendees=["Lee@Example.org"], leads=_LEADS)
    assert key == "globex::platform engineer"


def test_event_matches_a_lead_by_company_in_the_title():
    key = gc.match_event_to_lead_keys(summary="Globex screen", attendees=[], leads=_LEADS)
    assert key == "globex::platform engineer"


def test_event_matches_a_lead_by_a_long_title_and_skips_keyless_leads():
    leads = [
        {"normalizedKey": "", "company": "Initech", "title": "Staff Engineer"},
        {"normalizedKey": "hooli::staff engineer", "company": "Hooli", "title": "Staff Engineer"},
    ]
    key = gc.match_event_to_lead_keys(summary="Chat about the staff engineer role", attendees=[], leads=leads)
    assert key == "hooli::staff engineer"


def test_short_title_alone_does_not_match():
    assert gc.match_event_to_lead_keys(summary="QA sync", attendees=[], leads=_LEADS) is None


def test_empty_event_or_no_match_returns_none():
    assert gc.match_event_to_lead_keys(summary="", attendees=[], leads=_LEADS) is None
    assert gc.match_event_to_lead_keys(summary="Dentist", attendees=["x@example.net"], leads=_LEADS) is None
