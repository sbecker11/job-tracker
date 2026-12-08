"""Tests for pipeline/experience_matrix.py (REQUIREMENTS EVAL-16).

Everything here is made up: the catalog, the skills, the lead. The model call
is always a fake, and the mapping cache is always a file under `tmp_path`.
"""

from __future__ import annotations

import copy
import json
import zipfile
from xml.etree import ElementTree

import pytest

from job_tracker.pipeline import experience_matrix as em
from job_tracker.pipeline import store
from job_tracker.pipeline.llm_apply import LLMApplyError

CATALOG = {
    "years_rounding": "ceil",
    "engagements": [
        {
            "id": "eng-acme",
            "name": "Acme (consulting)",
            "first": "06/2017",
            "last": "11/2019",
            "credited_months": 36,
            "evidence": "Wrote Python batch jobs on a widget cluster and loaded the results into PostgreSQL.",
        },
        {
            "id": "eng-globex",
            "name": "Globex",
            "first": "03/2025",
            "last": "07/2025",
            "evidence": "Python admin tools with REST endpoints.",
        },
        {
            "id": "eng-initech",
            "name": "Initech",
            "first": "10/2019",
            "last": "01/2020",
            "credited_months": None,
            "evidence": "Kafka event streams feeding a reporting store.",
        },
    ],
    "projects": [
        {
            "id": "proj-widget",
            "name": "widget-engine",
            "months_with_commits": ["2025-07", "2025-08", "2026-03", "2025-08"],
            "evidence": "Java service with a PostgreSQL store.",
        }
    ],
}
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _catalog(**changes) -> em.Catalog:
    return em.parse_catalog({**copy.deepcopy(CATALOG), **changes})


def _rows(catalog: em.Catalog, *ids: str) -> list[em.EvidenceRow]:
    return [catalog.by_id()[i] for i in ids]


class FakeLLM:
    """Stands in for the model: records each call and answers from a dict."""

    def __init__(self, reply, cost=0.02):
        self.reply = reply
        self.cost = cost
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, system: str, user: str):
        self.calls.append((system, json.loads(user)))
        return self.reply, self.cost


# --- month arithmetic --------------------------------------------------------


def test_span_is_inclusive_of_both_ends():
    assert em.span_months("03/2025", "07/2025") == ["2025-03", "2025-04", "2025-05", "2025-06", "2025-07"]
    assert em.span_months("12/2019", "1/2020") == ["2019-12", "2020-01"]
    assert em.span_months("05/2021", "05/2021") == ["2021-05"]


def test_engagement_and_project_months():
    catalog = _catalog()
    rows = catalog.by_id()
    assert len(rows["eng-acme"].months) == 30 and rows["eng-acme"].extra_months == 6
    assert len(rows["eng-globex"].months) == 5 and rows["eng-globex"].extra_months == 0
    assert rows["eng-initech"].extra_months == 0  # credited_months: null
    # A project covers exactly its listed months; a month listed twice is one month.
    assert rows["proj-widget"].months == {"2025-07", "2025-08", "2026-03"}
    assert rows["proj-widget"].dates == "3 months with commits, 2025-07 to 2026-03"
    assert rows["eng-acme"].dates == "06/2017 to 11/2019"


def test_overlapping_months_count_once():
    catalog = _catalog()
    # Globex 03-07/2025 (5) and the project (3) share 2025-07.
    assert em.months_of_experience(_rows(catalog, "eng-globex", "proj-widget")) == 7
    # Acme (30) and Initech (4) share 10/2019 and 11/2019; Acme's 6 credited extra months are added.
    assert em.months_of_experience(_rows(catalog, "eng-acme", "eng-initech")) == 38


def test_credited_months_add_only_the_part_beyond_the_span():
    catalog = _catalog()
    assert em.months_of_experience(_rows(catalog, "eng-acme")) == 36
    # The same row passed twice still counts once.
    assert em.months_of_experience(_rows(catalog, "eng-acme", "eng-acme")) == 36
    smaller = copy.deepcopy(CATALOG)
    smaller["engagements"][0]["credited_months"] = 12  # less than the 30-month span: nothing added, nothing removed
    assert em.months_of_experience([em.parse_catalog(smaller).by_id()["eng-acme"]]) == 30
    assert em.months_of_experience([]) == 0


@pytest.mark.parametrize(
    ("months", "ceil", "half_up"),
    [(0, 0, 0), (1, 1, 0), (5, 1, 0), (6, 1, 1), (12, 1, 1), (13, 2, 1), (17, 2, 1), (18, 2, 2), (38, 4, 3)],
)
def test_years_rounding(months, ceil, half_up):
    assert em.years_of_experience(months) == ceil
    assert em.years_of_experience(months, "ceil") == ceil
    assert em.years_of_experience(months, "round") == half_up


# --- catalog loading and validation ------------------------------------------


def test_catalog_path_default_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv(em.CATALOG_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert em.catalog_path() == tmp_path / "workspace-spexture/skills-experience-matrix/data/evidence_catalog.json"
    monkeypatch.setenv(em.CATALOG_ENV, str(tmp_path / "elsewhere.json"))
    assert em.catalog_path() == tmp_path / "elsewhere.json"


def test_load_catalog_from_file_and_env(monkeypatch, tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(CATALOG), encoding="utf-8")
    assert [r.id for r in em.load_catalog(path).rows] == ["eng-acme", "eng-globex", "eng-initech", "proj-widget"]
    monkeypatch.setenv(em.CATALOG_ENV, str(path))
    assert em.load_catalog().years_rounding == "ceil"


def test_missing_catalog_says_where_it_looked(tmp_path):
    with pytest.raises(em.CatalogError) as err:
        em.load_catalog(tmp_path / "nope.json")
    assert "not found" in str(err.value) and "nope.json" in str(err.value) and em.CATALOG_ENV in str(err.value)


def test_catalog_that_is_not_json(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(em.CatalogError, match="not valid JSON"):
        em.load_catalog(path)


def test_malformed_catalog_error_names_the_file_and_the_row(tmp_path):
    bad = copy.deepcopy(CATALOG)
    bad["engagements"][1]["last"] = "2025-07"
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(em.CatalogError) as err:
        em.load_catalog(path)
    assert "catalog.json" in str(err.value) and "engagements[1].last" in str(err.value)


def _with(section: str, **fields) -> dict:
    data = copy.deepcopy(CATALOG)
    for key, value in fields.items():
        if value is ...:
            data[section][0].pop(key)
        else:
            data[section][0][key] = value
    return data


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (["not", "an", "object"], "must be a JSON object"),
        ({**CATALOG, "years_rounding": "floor"}, "years_rounding"),
        ({**CATALOG, "engagements": {"id": "x"}}, '"engagements" must be a list'),
        ({**CATALOG, "projects": ["proj-widget"]}, "projects[0] must be an object"),
        ({"engagements": [], "projects": []}, "no engagements and no projects"),
        (_with("engagements", first="June 2017"), "engagements[0].first"),
        (_with("engagements", first="13/2017"), "not a month written MM/YYYY"),
        (_with("engagements", last=...), "engagements[0].last"),
        (_with("engagements", last="05/2017"), "before first month"),
        (_with("engagements", credited_months=-1), "credited_months"),
        (_with("engagements", credited_months=True), "credited_months"),
        (_with("engagements", credited_months=36.5), "credited_months"),
        (_with("engagements", id=""), '"id" must be non-empty text'),
        (_with("engagements", name=...), '"name" must be non-empty text'),
        (_with("engagements", evidence=...), '"evidence" must be text'),
        (_with("projects", months_with_commits="2026-03"), "months_with_commits"),
        (_with("projects", months_with_commits=["03/2026"]), "not a month written YYYY-MM"),
        (_with("projects", months_with_commits=["2026-13"]), "not a month written YYYY-MM"),
        (_with("projects", id="eng-acme"), "used by more than one row"),
    ],
)
def test_catalog_validation_errors(data, message):
    with pytest.raises(em.CatalogError) as err:
        em.parse_catalog(data)
    assert message in str(err.value)


def test_catalog_defaults():
    catalog = em.parse_catalog({"projects": [{"id": "p", "name": "P", "months_with_commits": [], "evidence": ""}]})
    assert catalog.years_rounding == "ceil"
    assert catalog.rows[0].months == frozenset() and catalog.rows[0].dates == "no months with commits"


# --- mapping: prompt, validation, cache --------------------------------------


def cite(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    """Cited rows in the reply's shape: (catalog id, quote from that row's evidence)."""
    return [{"id": row_id, "quote": quote} for row_id, quote in pairs]


PYTHON_ACME = ("eng-acme", "Wrote Python batch jobs")
PYTHON_GLOBEX = ("eng-globex", "Python admin tools")
KAFKA_INITECH = ("eng-initech", "Kafka event streams")
JAVA_WIDGET = ("proj-widget", "Java service")


def test_prompt_states_the_rules_and_carries_the_catalog():
    catalog = _catalog()
    system = em.SYSTEM_PROMPT
    assert "Cite only ids that appear in the catalog" in system
    # One test for every skill and row pair, and both kinds of error named.
    assert "would a careful reader of that row's evidence text alone agree" in system
    assert "a wrong row overstates the candidate and a missed row understates them" in system
    assert '"no_evidence"' in system and "empty string when the catalog supports the skill fully" in system
    # The quote rule: every cited row carries words copied from its own evidence.
    assert 'Every cited row needs a "quote"' in system and "copied exactly" in system
    assert "A row with no phrase to quote must be left out" in system
    assert '{"id": "<catalog id>", "quote": "<words copied from that row\'s evidence>"}' in system
    # Recall: every row is read for every skill; an unambiguous instance counts, a merely similar tool does not.
    assert "for each skill check every catalog row, from the first to the last" in system
    assert "can only be an instance of the skill" in system and "by another common name" in system
    assert "Flask is not FastAPI" in system and "JavaScript is not TypeScript" in system
    # What does not count: another vendor's tool, other people's work, facts that are not in the text.
    assert "BigQuery is Google Cloud, not AWS" in system
    assert 'leading "full-stack engineers" is not full-stack development' in system
    assert "A row's name and dates are not evidence" in system
    # Broad skills and skills that join two things have their own rules.
    assert "names one of its recognised branches" in system and "a row that shows any of these shows AI" in system
    assert "Full-stack development needs a user-facing front end" in system
    assert "does not say the server was written in TypeScript" in system
    sent = json.loads(em.user_prompt(["Python", "Kafka"], catalog))
    assert sent["skills"] == ["Python", "Kafka"]
    assert sent["catalog"][0] == {
        "id": "eng-acme",
        "name": "Acme (consulting)",
        "kind": "engagement",
        "dates": "06/2017 to 11/2019",
        "evidence": CATALOG["engagements"][0]["evidence"],
    }
    assert [r["id"] for r in sent["catalog"]] == ["eng-acme", "eng-globex", "eng-initech", "proj-widget"]
    # The rows that name a skill outright are found by a text search and sent as a floor.
    assert sent["named_in"] == {"Python": ["eng-acme", "eng-globex"], "Kafka": ["eng-initech"]}
    assert '"named_in" comes from a plain text search' in system
    assert "unless the text says the skill was not used there" in system and "The list is only a floor" in system


def test_literal_mentions_are_whole_words_in_catalog_order():
    catalog = _catalog()
    assert em.literal_mentions("python", catalog) == ["eng-acme", "eng-globex"]
    assert em.literal_mentions("PostgreSQL", catalog) == ["eng-acme", "proj-widget"]
    assert em.literal_mentions("Java  service", catalog) == ["proj-widget"]  # spacing and case ignored
    # A name inside a longer word is not a mention, and a skill nobody names has no rows.
    assert em.literal_mentions("Post", catalog) == [] and em.literal_mentions("Wid", catalog) == []
    assert em.literal_mentions("Kubernetes", catalog) == [] and em.literal_mentions("  ", catalog) == []
    assert "named_in" in json.loads(em.user_prompt(["Kubernetes"], catalog))
    assert json.loads(em.user_prompt(["Kubernetes"], catalog))["named_in"] == {}
    # Punctuation in a name is matched as written.
    special = _catalog(projects=[{**CATALOG["projects"][0], "evidence": "C++ and Node.js tools."}])
    assert em.literal_mentions("C++", special) == ["proj-widget"] and em.literal_mentions("node.js", special) == ["proj-widget"]
    assert em.literal_mentions("C", special) == [] and em.literal_mentions("Node", special) == ["proj-widget"]


def test_quote_in_evidence_ignores_case_and_spacing_only():
    row = _catalog().by_id()["eng-acme"]  # "Wrote Python batch jobs on a widget cluster and loaded ..."
    assert em.quote_in_evidence("Python batch jobs", row)
    assert em.quote_in_evidence("  python   BATCH\n jobs ", row)
    assert em.quote_in_evidence("PostgreSQL.", row)
    assert not em.quote_in_evidence("Python jobs", row)  # words from separate places
    assert not em.quote_in_evidence("Python batch job runs", row)
    assert not em.quote_in_evidence("Kafka", row)
    for nothing in ("", "   ", None, 7, ["Python"]):
        assert not em.quote_in_evidence(nothing, row)


def test_validate_mapping_keeps_only_rows_with_a_real_quote():
    catalog = _catalog()
    reply = {
        "Python": {
            "rows": [
                {"id": "eng-globex", "quote": "python  ADMIN tools"},  # case and spacing differ: kept
                {"id": "eng-acme", "quote": "Python on a cluster"},  # not in the evidence: dropped
                {"id": "eng-initech", "quote": "Wrote Python batch jobs"},  # another row's words: dropped
                {"id": "proj-widget", "quote": ""},  # empty quote: dropped
                {"id": "eng-made-up", "quote": "Python"},  # unknown id: dropped
            ],
            "no_evidence": "",
        },
        "Kafka": {"rows": ["eng-initech", {"id": "eng-initech"}, {"quote": "Kafka"}, 7], "no_evidence": ""},
        "PostgreSQL": {"rows": cite(("proj-widget", "PostgreSQL store"), ("eng-acme", "into PostgreSQL"))},
    }
    got = {m.skill: m for m in em.validate_mapping(reply, ["Python", "Kafka", "PostgreSQL"], catalog)}
    assert got["Python"].quotes == {"eng-globex": "python ADMIN tools"}
    assert got["Python"].row_ids == ["eng-globex"] and got["Python"].no_evidence == ""
    # A bare id (the old reply shape), a row with no quote, and a row with no id are all dropped.
    assert got["Kafka"].quotes == {} and got["Kafka"].no_evidence == em.NO_ROWS_NOTE and got["Kafka"].mapped
    # Rows come back in catalog order whatever order the reply used.
    assert list(got["PostgreSQL"].quotes.items()) == [
        ("eng-acme", "into PostgreSQL"),
        ("proj-widget", "PostgreSQL store"),
    ]


def test_validate_mapping_keeps_the_callers_order_and_marks_missing_skills():
    catalog = _catalog()
    reply = {
        "Kafka": {"rows": cite(KAFKA_INITECH), "no_evidence": ""},
        "python": {
            "rows": cite(PYTHON_GLOBEX, PYTHON_ACME, ("eng-acme", "batch jobs")),
            "no_evidence": "  No  production\nweb use. ",
        },
        "Rust": {"rows": [], "no_evidence": ""},
        "Go": {"rows": "eng-acme"},
        "Scala": "eng-acme",
        "Never asked for": {"rows": cite(PYTHON_ACME)},
    }
    got = em.validate_mapping(reply, ["Python", "Kafka", "Rust", "Go", "Scala", "Haskell"], catalog)
    assert [m.skill for m in got] == ["Python", "Kafka", "Rust", "Go", "Scala", "Haskell"]
    by = {m.skill: m for m in got}
    # Reply key in another case still matches; a row cited twice counts once, with its first quote.
    assert by["Python"].row_ids == ["eng-acme", "eng-globex"]
    assert by["Python"].quotes["eng-acme"] == "Wrote Python batch jobs"
    assert by["Python"].no_evidence == "No production web use."
    assert by["Kafka"].row_ids == ["eng-initech"] and by["Kafka"].no_evidence == ""
    assert by["Rust"].row_ids == [] and by["Rust"].no_evidence == em.NO_ROWS_NOTE and by["Rust"].mapped
    assert by["Go"].row_ids == [] and by["Go"].mapped
    for missing in ("Scala", "Haskell"):
        assert by[missing].row_ids == [] and by[missing].no_evidence == "No mapping returned."
        assert not by[missing].mapped


def test_a_note_from_the_model_is_kept_when_every_row_is_dropped():
    reply = {"FastAPI": {"rows": cite(("eng-globex", "FastAPI endpoints")), "no_evidence": "Only Flask-like tools."}}
    got = em.validate_mapping(reply, ["FastAPI"], _catalog())
    assert got[0].quotes == {} and got[0].no_evidence == "Only Flask-like tools."


def test_validate_mapping_with_a_reply_that_is_not_an_object():
    got = em.validate_mapping(["Python"], ["Python"], _catalog())
    assert got == [em.SkillMapping("Python", {}, "No mapping returned.", mapped=False)]


def test_unique_skills_and_normalizing():
    assert em.unique_skills([" Python ", "python", "", None, "Postgres", "PostgreSQL", "REST  APIs"]) == [
        "Python",
        "Postgres",
        "REST APIs",
    ]
    assert em.normalize_skill("Postgres") == em.normalize_skill("postgresql") == "postgresql"


def test_second_run_makes_no_llm_call(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "skills" / "experience_matrix_map.json"
    llm = FakeLLM(
        {
            "Python": {"rows": cite(PYTHON_ACME, PYTHON_GLOBEX), "no_evidence": ""},
            "Kafka": {"rows": cite(KAFKA_INITECH), "no_evidence": "Only four months."},
        }
    )
    first = em.map_skills(["Python", "Kafka"], catalog, call_llm=llm, cache_path=cache)
    assert first.llm_calls == 1 and first.cost_usd == 0.02
    assert len(llm.calls) == 1 and llm.calls[0][0] == em.SYSTEM_PROMPT
    assert llm.calls[0][1]["skills"] == ["Python", "Kafka"]

    second = em.map_skills(["Kafka", "Python"], catalog, call_llm=llm, cache_path=cache)
    assert len(llm.calls) == 1, "every skill was cached: no call"
    assert second.llm_calls == 0 and second.cost_usd == 0.0
    assert [(m.skill, m.quotes, m.no_evidence) for m in second.mappings] == [
        ("Kafka", dict([KAFKA_INITECH]), "Only four months."),
        ("Python", dict([PYTHON_ACME, PYTHON_GLOBEX]), ""),
    ]
    assert em.pending_skills(["Python", "Kafka", "Rust"], catalog, cache_path=cache) == ["Rust"]


def test_only_new_skills_are_sent_and_all_in_one_call(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    llm = FakeLLM({"Python": {"rows": cite(PYTHON_ACME)}})
    em.map_skills(["Python"], catalog, call_llm=llm, cache_path=cache)
    llm.reply = {"Java": {"rows": cite(JAVA_WIDGET)}, "Kafka": {"rows": cite(KAFKA_INITECH)}}
    # "python" is the cached skill in another case; "JAVA" repeats "Java".
    result = em.map_skills(["Java", "python", "Kafka", "JAVA"], catalog, call_llm=llm, cache_path=cache)
    assert len(llm.calls) == 2
    assert llm.calls[1][1]["skills"] == ["Java", "Kafka"]
    assert [(m.skill, m.row_ids) for m in result.mappings] == [
        ("Java", ["proj-widget"]),
        ("python", ["eng-acme"]),
        ("Kafka", ["eng-initech"]),
    ]


def test_same_skill_under_another_spelling_shares_the_cache(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    llm = FakeLLM({"PostgreSQL": {"rows": cite(("eng-acme", "into PostgreSQL"), ("proj-widget", "PostgreSQL store"))}})
    em.map_skills(["PostgreSQL"], catalog, call_llm=llm, cache_path=cache)
    again = em.map_skills(["postgres"], catalog, call_llm=llm, cache_path=cache)
    assert len(llm.calls) == 1
    assert again.mappings[0].skill == "postgres" and again.mappings[0].row_ids == ["eng-acme", "proj-widget"]


def test_changing_evidence_text_invalidates_the_cache(tmp_path):
    cache = tmp_path / "map.json"
    llm = FakeLLM({"Python": {"rows": cite(PYTHON_ACME)}})
    before = _catalog()
    em.map_skills(["Python"], before, call_llm=llm, cache_path=cache)

    changed = copy.deepcopy(CATALOG)
    changed["engagements"][1]["evidence"] = "Ruby admin tools."
    after = em.parse_catalog(changed)
    assert em.catalog_fingerprint(after) != em.catalog_fingerprint(before)
    assert em.pending_skills(["Python"], after, cache_path=cache) == ["Python"]
    em.map_skills(["Python"], after, call_llm=llm, cache_path=cache)
    assert len(llm.calls) == 2

    # Dates and names are not evidence: changing them keeps the mapping (the count is redone anyway).
    redated = copy.deepcopy(CATALOG)
    redated["engagements"][0]["last"] = "12/2019"
    redated["engagements"][0]["name"] = "Acme Ltd"
    assert em.catalog_fingerprint(em.parse_catalog(redated)) == em.catalog_fingerprint(before)
    # A new row id changes it.
    renamed = copy.deepcopy(CATALOG)
    renamed["projects"][0]["id"] = "proj-other"
    assert em.catalog_fingerprint(em.parse_catalog(renamed)) != em.catalog_fingerprint(before)


def test_skill_missing_from_the_reply_is_reported_and_asked_again(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    llm = FakeLLM({"Python": {"rows": cite(PYTHON_ACME)}})
    result = em.map_skills(["Python", "Kafka"], catalog, call_llm=llm, cache_path=cache)
    assert [(m.skill, m.row_ids, m.no_evidence) for m in result.mappings] == [
        ("Python", ["eng-acme"], ""),
        ("Kafka", [], "No mapping returned."),
    ]
    assert em.pending_skills(["Python", "Kafka"], catalog, cache_path=cache) == ["Kafka"]


def test_cache_file_holds_ids_and_quotes_and_bad_entries_are_not_used(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    em.map_skills(["Python"], catalog, call_llm=FakeLLM({"Python": {"rows": cite(PYTHON_ACME)}}), cache_path=cache)
    stored = json.loads(cache.read_text(encoding="utf-8"))
    key = em.mapping_key("Python", em.catalog_fingerprint(catalog))
    assert stored == {key: {"skill": "python", "rows": cite(PYTHON_ACME), "no_evidence": ""}}
    assert CATALOG["engagements"][0]["evidence"] not in cache.read_text(encoding="utf-8")

    def reuse(entry) -> bool:
        cache.write_text(json.dumps({key: entry}), encoding="utf-8")
        return em.pending_skills(["Python"], catalog, cache_path=cache) == []

    assert reuse({"rows": cite(PYTHON_ACME, PYTHON_GLOBEX), "no_evidence": ""})
    assert reuse({"rows": []})
    # The same check as for a fresh reply: a cached row whose quote is not in the evidence is not trusted.
    assert not reuse({"rows": cite(PYTHON_ACME, ("eng-globex", "Python web services"))})
    assert not reuse({"rows": ["eng-acme"]})  # an entry in the old shape, without quotes
    assert not reuse({"rows": "eng-acme"})  # damaged by hand
    assert not reuse("eng-acme")


def test_mappings_cached_before_the_quote_rule_are_not_reused(tmp_path, monkeypatch):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    fingerprint = em.catalog_fingerprint(catalog)
    current = em.mapping_key("Python", fingerprint)
    with monkeypatch.context() as earlier:
        earlier.setattr(em, "MAPPING_VERSION", em.MAPPING_VERSION - 1)
        older = em.mapping_key("Python", fingerprint)
    assert em.MAPPING_VERSION >= 3 and older != current

    cache.write_text(json.dumps({older: {"skill": "python", "rows": cite(PYTHON_ACME)}}), encoding="utf-8")
    assert em.pending_skills(["Python"], catalog, cache_path=cache) == ["Python"]
    llm = FakeLLM({"Python": {"rows": cite(PYTHON_GLOBEX)}})
    result = em.map_skills(["Python"], catalog, call_llm=llm, cache_path=cache)
    assert len(llm.calls) == 1 and result.mappings[0].row_ids == ["eng-globex"]
    assert set(json.loads(cache.read_text(encoding="utf-8"))) == {older, current}


def test_default_cache_path_is_under_var_skills(tmp_path, monkeypatch):
    assert em.MAP_CACHE.parts[-3:] == ("var", "skills", "experience_matrix_map.json")
    monkeypatch.setattr(em, "MAP_CACHE", tmp_path / "default.json")
    em.map_skills(["Python"], _catalog(), call_llm=FakeLLM({"Python": {"rows": []}}))
    assert (tmp_path / "default.json").exists()
    assert em.pending_skills(["Python"], _catalog()) == []


class _Block:
    type = "text"

    def __init__(self, text):
        self.text = text


class _Client:
    """A fake LLM client in the shape `_call_and_parse_json` expects."""

    def __init__(self, payload):
        self.payload = payload
        self.messages = self
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        usage = type("Usage", (), {"input_tokens": 1000, "output_tokens": 200})()
        return type("Response", (), {"content": [_Block(json.dumps(self.payload))], "usage": usage})()


def test_default_llm_call_goes_through_the_shared_json_helper(tmp_path, capsys):
    catalog = _catalog()
    client = _Client({"Python": {"rows": cite(PYTHON_GLOBEX), "no_evidence": ""}})
    result = em.map_skills(["Python"], catalog, model="grok-4.7", client=client, cache_path=tmp_path / "map.json")
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request["system"] == em.SYSTEM_PROMPT and request["model"] == "grok-4.7"
    assert request["max_tokens"] == em.MAX_TOKENS == 20000
    # The model reasons, at a bounded effort. "thinking" is never sent: some models reject "disabled".
    assert "thinking" not in request and request["output_config"] == {"effort": em.EFFORT}
    assert em.EFFORT == "low"
    assert json.loads(request["messages"][0]["content"])["skills"] == ["Python"]
    assert result.llm_calls == 1 and result.cost_usd > 0
    assert result.mappings[0].quotes == {"eng-globex": "Python admin tools"}
    assert f"[llm {em.STEP}]" in capsys.readouterr().out


def test_default_llm_call_builds_a_client_with_the_long_timeout(tmp_path, monkeypatch):
    from job_tracker.pipeline import llm_provider

    made: list[dict] = []
    client = _Client({"Python": {"rows": [], "no_evidence": ""}})

    def fake_client(**kwargs):
        made.append(kwargs)
        return client

    monkeypatch.setattr(llm_provider, "client", fake_client)
    em.map_skills(["Python"], _catalog(), model="grok-4.7", cache_path=tmp_path / "map.json")
    assert len(client.requests) == 1
    assert [kwargs["timeout_s"] for kwargs in made] == [em.CALL_TIMEOUT_S] and em.CALL_TIMEOUT_S == 600.0


class _FailingClient:
    def __init__(self, error):
        self.error = error
        self.messages = self

    def create(self, **kwargs):
        raise self.error


def _rejected_request():
    import anthropic
    import httpx2

    response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.example.test/v1/messages"))
    return anthropic.BadRequestError("thinking.type.disabled is not supported", response=response, body=None)


@pytest.mark.parametrize(
    "client",
    [
        _FailingClient(_rejected_request()),
        _FailingClient(LLMApplyError("daily cap reached")),
        _Client("not an object"),
    ],
    ids=["request rejected", "provider error", "reply is not a JSON object"],
)
def test_a_failed_mapping_call_is_one_named_error(tmp_path, client):
    cache = tmp_path / "map.json"
    with pytest.raises(em.MappingError, match="the mapping call on grok-4.7 failed: "):
        em.map_skills(["Python"], _catalog(), model="grok-4.7", client=client, cache_path=cache)
    assert not cache.exists(), "nothing is cached for a call that failed"


def test_skills_go_to_the_model_in_groups(tmp_path):
    catalog = _catalog()
    skills = [f"Skill {n}" for n in range(em.SKILLS_PER_CALL * 2 + 1)]
    llm = FakeLLM({s: {"rows": [], "no_evidence": ""} for s in skills}, cost=0.01)
    result = em.map_skills(skills, catalog, call_llm=llm, cache_path=tmp_path / "map.json")
    sent = [call[1]["skills"] for call in llm.calls]
    assert [len(group) for group in sent] == [em.SKILLS_PER_CALL, em.SKILLS_PER_CALL, 1]
    assert [s for group in sent for s in group] == skills, "every skill once, order kept"
    assert result.llm_calls == 3 and result.cost_usd == pytest.approx(0.03)
    assert [m.skill for m in result.mappings] == skills


def test_groups_already_mapped_are_kept_when_a_later_call_fails(tmp_path):
    catalog = _catalog()
    cache = tmp_path / "map.json"
    skills = [f"Skill {n}" for n in range(em.SKILLS_PER_CALL + 2)]

    class FailsOnSecondCall(FakeLLM):
        def __call__(self, system, user):
            if self.calls:
                raise em.MappingError("the mapping call failed")
            return super().__call__(system, user)

    llm = FailsOnSecondCall({s: {"rows": [], "no_evidence": ""} for s in skills})
    with pytest.raises(em.MappingError):
        em.map_skills(skills, catalog, call_llm=llm, cache_path=cache)
    assert em.pending_skills(skills, catalog, cache_path=cache) == skills[em.SKILLS_PER_CALL :]


def test_predicted_cost():
    catalog = _catalog()
    assert em.predicted_cost([], catalog, model="grok-4.7") == 0.0
    one = em.predicted_cost(["Python"], catalog, model="grok-4.7")
    assert one is not None and one > 0
    assert em.predicted_cost(["Python"], catalog) is None or em.predicted_cost(["Python"], catalog) > 0
    # One estimate per call: a second group costs about as much again.
    full = [f"Skill {n}" for n in range(em.SKILLS_PER_CALL)]
    one_call = em.predicted_cost(full, catalog, model="grok-4.7")
    two_calls = em.predicted_cost([*full, "One more"], catalog, model="grok-4.7")
    assert two_calls > one_call * 1.5
    assert em.predicted_cost(["Python"], catalog, model="a-model-with-no-price") is None


# --- a lead's skills ---------------------------------------------------------


def _add_skill(conn, key: str, canonical: str, category: str, importance: str | None) -> None:
    conn.execute(
        "INSERT INTO lead_skills (job_key, skill, canonical, category, importance) VALUES (?, ?, ?, ?, ?)",
        (key, canonical, canonical, category, importance),
    )


def test_lead_skill_names_required_first_then_preferred(tmp_path):
    conn = store.connect(tmp_path / "leads.db")
    key = "acme::senior widget engineer"
    for canonical, category, importance in [
        ("dbt", "data", "preferred"),
        ("Python", "language", "required"),
        ("Kafka", "data", "required"),
        ("airflow", "data", "required"),
        ("Rust", "language", "preferred"),
        ("python", "language", "preferred"),  # already required: listed once
        ("Kafka", "data", "required"),  # a repeat
        ("Teamwork", "soft", None),  # no importance stored: treated as required
    ]:
        _add_skill(conn, key, canonical, category, importance)
    _add_skill(conn, "globex::data engineer", "Scala", "language", "required")
    conn.commit()

    assert em.lead_skill_names(conn, key) == ["airflow", "Kafka", "Python", "Teamwork", "dbt", "Rust"]
    assert em.lead_skill_names(conn, key) == em.lead_skill_names(conn, key)
    assert em.lead_skill_names(conn, key, required_only=True) == ["airflow", "Kafka", "Python", "Teamwork"]
    assert em.lead_skill_names(conn, "nobody::nothing") == []


# --- the matrix and the workbook ---------------------------------------------


def _matrix() -> list[em.MatrixRow]:
    catalog = _catalog()
    mappings = [
        em.SkillMapping("Python", {"eng-acme": "Wrote Python batch jobs", "eng-initech": "Kafka event streams"}, ""),
        em.SkillMapping(
            'R&D <platforms> "quoted"',
            {"eng-globex": "REST endpoints", "proj-widget": "Java service", "eng-gone": "anything"},
            "No R&D of <new> kinds.\x07",
        ),
        em.SkillMapping("Rust", {}, em.NO_ROWS_NOTE),
    ]
    return em.build_matrix(mappings, catalog)


def test_build_matrix_counts_whole_rows():
    rows = _matrix()
    assert [(r.number, r.skill, r.months, r.years) for r in rows] == [
        (1, "Python", 38, 4),
        (2, 'R&D <platforms> "quoted"', 7, 1),
        (3, "Rust", 0, 0),
    ]
    assert rows[0].rows_counted == 'Acme (consulting) ("Wrote Python batch jobs"); Initech ("Kafka event streams")'
    # An id not in the catalog is not counted.
    assert rows[1].rows_counted == 'Globex ("REST endpoints"); widget-engine ("Java service")'
    assert rows[2].rows_counted == "" and rows[2].no_evidence == em.NO_ROWS_NOTE


def test_build_matrix_uses_the_catalogs_rounding():
    mapping = em.SkillMapping("Python", {"eng-acme": "Python", "eng-initech": "Kafka"}, "")
    half_up = em.build_matrix([mapping], _catalog(years_rounding="round"))
    assert (half_up[0].months, half_up[0].years) == (38, 3)


def test_format_table():
    text = em.format_table(_matrix())
    lines = text.splitlines()
    assert lines[0].split()[:4] == ["#", "Skills", "Months", "Years"]
    assert lines[1].split()[:4] == ["1", "Python", "38", "4"]
    assert lines[1].endswith('- | Acme (consulting) ("Wrote Python batch jobs"); Initech ("Kafka event streams")')
    assert lines[3].endswith(f"{em.NO_ROWS_NOTE} | -")
    assert em.format_table([]).count("\n") == 0


def _sheet(path):
    """The sheet as rows of (value, is_number), read back from the zip."""
    with zipfile.ZipFile(path) as archive:
        strings = [
            "".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t"))
            for si in ElementTree.fromstring(archive.read("xl/sharedStrings.xml")).findall("m:si", NS)
        ]
        sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    table = []
    for row in sheet.find("m:sheetData", NS).findall("m:row", NS):
        cells = []
        for cell in row.findall("m:c", NS):
            value = cell.find("m:v", NS).text
            if cell.get("t") == "s":
                cells.append((strings[int(value)], False))
            else:
                assert cell.get("t") is None
                cells.append((int(value), True))
        table.append(cells)
    return table, sheet


def test_xlsx_round_trip(tmp_path):
    out = em.write_xlsx(_matrix(), tmp_path / "new folder" / "SkillsExperienceMatrix.xlsx")
    assert out.exists() and zipfile.is_zipfile(out)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert {
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/styles.xml",
            "xl/sharedStrings.xml",
            "xl/worksheets/sheet1.xml",
        } == names
        for name in names:  # every part is well-formed XML
            ElementTree.fromstring(archive.read(name))
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        sheets = workbook.find("m:sheets", NS).findall("m:sheet", NS)
        assert [s.get("name") for s in sheets] == ["Skills Matrix"]
        raw_strings = archive.read("xl/sharedStrings.xml").decode("utf-8")
        types = archive.read("[Content_Types].xml").decode("utf-8")
    assert "R&amp;D &lt;platforms&gt;" in raw_strings and "<platforms>" not in raw_strings
    assert "\x07" not in raw_strings
    for part in ("/xl/workbook.xml", "/xl/worksheets/sheet1.xml", "/xl/styles.xml", "/xl/sharedStrings.xml"):
        assert f'PartName="{part}"' in types

    table, sheet = _sheet(out)
    assert [value for value, _ in table[0]] == [
        "#",
        "Skills",
        "Candidate months experience",
        "Candidate years of experience",
        "Part with no evidence",
        "Rows counted",
    ]
    assert not any(is_number for _, is_number in table[0])
    assert table[1] == [
        (1, True),
        ("Python", False),
        (38, True),
        (4, True),
        ("", False),
        ('Acme (consulting) ("Wrote Python batch jobs"); Initech ("Kafka event streams")', False),
    ]
    assert table[2][1] == ('R&D <platforms> "quoted"', False)
    assert table[2][4] == ("No R&D of <new> kinds.", False)  # the control character is gone
    assert table[3][2:4] == [(0, True), (0, True)]
    assert len(table) == 4

    assert sheet.find("m:dimension", NS).get("ref") == "A1:F4"
    widths = [float(c.get("width")) for c in sheet.find("m:cols", NS).findall("m:col", NS)]
    assert len(widths) == 6 and widths[1] > widths[0] and widths[4] >= 40
    refs = [c.get("r") for c in sheet.find("m:sheetData", NS).findall("m:row", NS)[1].findall("m:c", NS)]
    assert refs == ["A2", "B2", "C2", "D2", "E2", "F2"]


def test_xlsx_is_the_same_file_for_the_same_matrix(tmp_path):
    first = em.write_xlsx(_matrix(), tmp_path / "a.xlsx").read_bytes()
    second = em.write_xlsx(_matrix(), tmp_path / "b.xlsx").read_bytes()
    assert first == second


def test_xlsx_with_no_rows_still_has_the_header(tmp_path):
    table, sheet = _sheet(em.write_xlsx([], tmp_path / "empty.xlsx"))
    assert len(table) == 1 and table[0][1] == ("Skills", False)
    assert sheet.find("m:dimension", NS).get("ref") == "A1:F1"
