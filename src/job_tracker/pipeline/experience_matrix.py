"""Skills experience matrix: months and years of documented experience for
each skill a lead asks for, or for any list of skills (REQUIREMENTS EVAL-16).

Evidence comes from a private JSON catalog kept outside this repo: one row per
engagement (a first and last month) or project (the months with commits), each
with free text saying what was done and with which tools.

Two steps, kept apart on purpose:
1. Map: one LLM call says which catalog rows support which skill, with a
   quote from each row's evidence text. A row is kept only when its quote is
   really in that text, so every counted row can be checked by eye. Answers
   are cached per skill, so the same skill gets the same rows for every lead
   and only new skills are sent.
2. Count: plain arithmetic over the supporting rows. No model is involved, so
   the numbers can be checked by hand against the catalog.

The cache names catalog rows, so it lives under var/ (gitignored) with the
other skills caches.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from job_tracker.pipeline.required_skills import canonical_skill
from job_tracker.pipeline.skills_analysis import CACHE_DIR, _read, _write

CATALOG_ENV = "JOB_TRACKER_EXPERIENCE_CATALOG_PATH"
_DEFAULT_CATALOG_PARTS = ("workspace-spexture", "skills-experience-matrix", "data", "evidence_catalog.json")
MAP_CACHE = CACHE_DIR / "experience_matrix_map.json"
XLSX_NAME = "SkillsExperienceMatrix.xlsx"
SHEET_NAME = "Skills Matrix"
HEADERS = (
    "#",
    "Skills",
    "Candidate months experience",
    "Candidate years of experience",
    "Part with no evidence",
    "Rows counted",
)
ROUNDINGS = ("ceil", "round")
NO_MAPPING_NOTE = "No mapping returned."
NO_ROWS_NOTE = "No evidence in the catalog."
MAX_NOTE_CHARS = 300
# The mapping call lets the model reason before it answers: no `thinking`
# argument is sent (some models reject "disabled"), and EFFORT bounds the
# reasoning. MAX_TOKENS covers reasoning plus reply. Fourteen skills in one
# call at the default effort used up all 20000 on two runs out of three and
# left no reply, so the skills go in groups of SKILLS_PER_CALL. A call can
# take longer than the usual 120 s.
MAX_TOKENS = 20000
EFFORT = "low"
SKILLS_PER_CALL = 6
CALL_TIMEOUT_S = 600.0
STEP = "experience_matrix_map"
# Part of every cache key. Bump it when the prompt or the reply shape changes,
# so mappings made under the old rules are asked for again.
MAPPING_VERSION = 3

# (system prompt, user prompt) -> (parsed JSON reply, cost in USD or None)
LLMCall = Callable[[str, str], tuple[dict[str, Any], float | None]]


class MappingError(RuntimeError):
    """The mapping call failed or its reply could not be read."""


class CatalogError(ValueError):
    """The evidence catalog is missing or not in the expected shape."""


@dataclass(frozen=True)
class EvidenceRow:
    id: str
    name: str
    kind: str  # "engagement" | "project"
    months: frozenset[str]  # calendar months covered, "YYYY-MM"
    extra_months: int  # credited months beyond the calendar span; no calendar position
    dates: str  # as shown to the model
    evidence: str


@dataclass(frozen=True)
class Catalog:
    rows: tuple[EvidenceRow, ...]
    years_rounding: str = "ceil"

    def by_id(self) -> dict[str, EvidenceRow]:
        return {r.id: r for r in self.rows}


@dataclass
class SkillMapping:
    skill: str
    quotes: dict[str, str]  # supporting row id -> words copied from that row's evidence; catalog order
    no_evidence: str
    mapped: bool = True  # False when the model's reply left this skill out

    @property
    def row_ids(self) -> list[str]:
        return list(self.quotes)


@dataclass
class MappingResult:
    mappings: list[SkillMapping]  # caller's skill order
    llm_calls: int = 0
    cost_usd: float = 0.0


@dataclass
class MatrixRow:
    number: int
    skill: str
    months: int
    years: int
    no_evidence: str
    rows_counted: str


# --- Catalog -----------------------------------------------------------------

_MM_YYYY_RE = re.compile(r"^(\d{1,2})/(\d{4})$")
_YYYY_MM_RE = re.compile(r"^(\d{4})-(\d{2})$")


def catalog_path() -> Path:
    override = os.environ.get(CATALOG_ENV)
    return Path(override).expanduser() if override else Path.home().joinpath(*_DEFAULT_CATALOG_PARTS)


def _month_index(text: Any, where: str) -> int:
    match = _MM_YYYY_RE.match(text) if isinstance(text, str) else None
    if not match or not 1 <= int(match.group(1)) <= 12:
        raise CatalogError(f"{where}: {text!r} is not a month written MM/YYYY")
    return int(match.group(2)) * 12 + int(match.group(1)) - 1


def span_months(first: str, last: str, where: str = "span") -> list[str]:
    """Every calendar month from `first` to `last` inclusive (both MM/YYYY), as YYYY-MM."""
    start, end = _month_index(first, f"{where}.first"), _month_index(last, f"{where}.last")
    if end < start:
        raise CatalogError(f"{where}: last month {last} is before first month {first}")
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(start, end + 1)]


def _text(item: dict[str, Any], key: str, where: str, *, allow_empty: bool = False) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not (allow_empty or value.strip()):
        raise CatalogError(f'{where}: "{key}" must be {"text" if allow_empty else "non-empty text"}')
    return value.strip()


def _engagement(item: dict[str, Any], where: str) -> EvidenceRow:
    months = span_months(item.get("first"), item.get("last"), where)
    credited = item.get("credited_months")
    if credited is not None and (isinstance(credited, bool) or not isinstance(credited, int) or credited < 0):
        raise CatalogError(f'{where}: "credited_months" must be a whole number of months, or left out')
    return EvidenceRow(
        id=_text(item, "id", where),
        name=_text(item, "name", where),
        kind="engagement",
        months=frozenset(months),
        extra_months=max(0, (credited or 0) - len(months)),
        dates=f"{item['first']} to {item['last']}",
        evidence=_text(item, "evidence", where, allow_empty=True),
    )


def _project(item: dict[str, Any], where: str) -> EvidenceRow:
    listed = item.get("months_with_commits")
    if not isinstance(listed, list):
        raise CatalogError(f'{where}: "months_with_commits" must be a list of YYYY-MM months')
    for month in listed:
        match = _YYYY_MM_RE.match(month) if isinstance(month, str) else None
        if not match or not 1 <= int(match.group(2)) <= 12:
            raise CatalogError(f"{where}: {month!r} is not a month written YYYY-MM")
    months = sorted(set(listed))
    dates = f"{len(months)} months with commits, {months[0]} to {months[-1]}" if months else "no months with commits"
    return EvidenceRow(
        id=_text(item, "id", where),
        name=_text(item, "name", where),
        kind="project",
        months=frozenset(months),
        extra_months=0,
        dates=dates,
        evidence=_text(item, "evidence", where, allow_empty=True),
    )


def parse_catalog(data: Any) -> Catalog:
    """Validate the catalog's shape. Raises CatalogError naming the bad part."""
    if not isinstance(data, dict):
        raise CatalogError("the catalog must be a JSON object")
    rounding = data.get("years_rounding", "ceil")
    if rounding not in ROUNDINGS:
        raise CatalogError(f'"years_rounding" must be "ceil" or "round", not {rounding!r}')
    rows: list[EvidenceRow] = []
    for section, build in (("engagements", _engagement), ("projects", _project)):
        items = data.get(section, [])
        if not isinstance(items, list):
            raise CatalogError(f'"{section}" must be a list')
        for i, item in enumerate(items):
            where = f"{section}[{i}]"
            if not isinstance(item, dict):
                raise CatalogError(f"{where} must be an object")
            rows.append(build(item, where))
    if not rows:
        raise CatalogError("the catalog has no engagements and no projects")
    seen: set[str] = set()
    for row in rows:
        if row.id in seen:
            raise CatalogError(f'the id "{row.id}" is used by more than one row')
        seen.add(row.id)
    return Catalog(rows=tuple(rows), years_rounding=rounding)


def load_catalog(path: Path | None = None) -> Catalog:
    path = Path(path) if path else catalog_path()
    if not path.is_file():
        raise CatalogError(f"Evidence catalog not found: {path}. Set {CATALOG_ENV} to where it is.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CatalogError(f"Evidence catalog {path} is not valid JSON: {exc}") from exc
    try:
        return parse_catalog(data)
    except CatalogError as exc:
        raise CatalogError(f"Evidence catalog {path}: {exc}") from exc


# --- Counting ----------------------------------------------------------------


def months_of_experience(rows: Iterable[EvidenceRow]) -> int:
    """Distinct calendar months the rows cover (an overlap counts once), plus
    each row's credited months beyond its own calendar span."""
    covered: set[str] = set()
    extra = 0
    for row in {r.id: r for r in rows}.values():
        covered |= row.months
        extra += row.extra_months
    return len(covered) + extra


def years_of_experience(months: int, rounding: str = "ceil") -> int:
    """months / 12, rounded up ("ceil") or half-up ("round"). 0 months is 0 years."""
    if months <= 0:
        return 0
    if rounding == "round":
        return (2 * months + 12) // 24
    return -(-months // 12)


# --- Mapping skills to catalog rows ------------------------------------------

SYSTEM_PROMPT = f"""You decide which rows of one candidate's evidence catalog support each skill in a list. \
The result is used to count months of experience, so a wrong row overstates the candidate and a missed \
row understates them. Both are errors.

The input is one JSON object: "catalog" (one row per engagement or project, each with an id, a name, \
its dates, and evidence text describing what was done and with which tools), "skills" (the skills to \
map) and "named_in".

"named_in" comes from a plain text search: for a skill, the ids of the rows whose evidence text \
contains the skill's name word for word. Cite every one of those rows, quoting the phrase that holds \
the name, unless the text says the skill was not used there ("not Spring Boot") or the word means \
something else in that row. The list is only a floor. A row can show a skill without naming it, so \
the rows outside the list still need the check below.

How to work: take the skills one at a time, and for each skill check every catalog row, from the first \
to the last. Judge each skill and row pair on its own, by one test: would a careful reader of that \
row's evidence text alone agree that the work in that row used this skill? Decide the same way every \
time, whatever the other skills in the list are.

A row passes the test when its evidence text
- names the skill, or names it by another common name, or
- names a tool that can only be an instance of the skill (FastAPI or PySpark shows Python; S3, Lambda \
or Glue shows AWS; LangChain or PyTorch shows AI).

A row fails the test when
- the tool it names is only similar or neighbouring (Flask is not FastAPI; JavaScript is not TypeScript);
- the tool belongs to another vendor or platform (BigQuery is Google Cloud, not AWS; Snowflake is not \
AWS; a skill that names one cloud is not shown by another cloud);
- the text describes other people or the surroundings and not the candidate's own work (leading \
"full-stack engineers" is not full-stack development; a client's industry is not a skill);
- the connection needs facts that are not in the text. A row's name and dates are not evidence.

Broad skills (full-stack development, front end, back end, AI, cloud, DevOps and the like) name a kind \
of work, not one tool. A row supports one when its evidence text names that kind of work, names one of \
its recognised branches, or names the concrete tools for every part of it in that same row.
- AI covers machine learning, NLP, computer vision, embeddings, recommendation systems and LLM \
applications: a row that shows any of these shows AI.
- Full-stack development needs a user-facing front end (React, Vue, JSP pages and the like) together \
with a server side (Express, FastAPI, Spring, a REST service and the like) in the same row: a data \
pipeline, an API with no user interface, a managed back end with no server code, or a single static \
page does not show it.

A skill that joins two things (TypeScript server frameworks, Python web APIs) needs the text to show \
them together. A row that names TypeScript and separately names Express does not say the server was \
written in TypeScript: leave it out and say so in "no_evidence".

Rules:
- Cite only ids that appear in the catalog. Never invent an id.
- Every cited row needs a "quote": the shortest phrase from that row's evidence text that shows the \
skill (a few words, 12 at most), copied exactly, character for character. Do not paraphrase it, do not \
shorten it with "...", and do not join words from separate places. Someone reading only the quote and \
the skill should see why the row counts. A quote that is not found in that row's evidence text is \
thrown away together with the row.
- A row with no phrase to quote must be left out.
- For each skill also give "no_evidence": a short note (max 25 words) naming the part of the skill \
that the catalog does not support. Use an empty string when the catalog supports the skill fully.

Output ONLY one JSON object, no prose, no markdown fences, with one key per skill exactly as given:
{{"<skill exactly as given>": {{"rows": [{{"id": "<catalog id>", "quote": "<words copied from that \
row's evidence>"}}, ...], "no_evidence": "<note, or empty>"}}, ...}}
A skill no row supports gets "rows": [] and a note such as "{NO_ROWS_NOTE}"
"""


def normalize_skill(text: str) -> str:
    """One spelling per skill for the cache: the stored canonical name, case folded."""
    return canonical_skill(text).casefold()


def unique_skills(skills: Iterable[str]) -> list[str]:
    """Blank entries dropped, repeats (by normalized text) dropped, order kept."""
    seen: set[str] = set()
    out: list[str] = []
    for skill in skills:
        text = re.sub(r"\s+", " ", str(skill or "")).strip()
        key = normalize_skill(text)
        if key and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def catalog_fingerprint(catalog: Catalog) -> str:
    """Changes when any row id or evidence text changes: a mapping made from
    other evidence is not reused."""
    h = hashlib.sha256()
    for row in sorted(catalog.rows, key=lambda r: r.id):
        h.update(row.id.encode("utf-8") + b"\x00" + row.evidence.encode("utf-8") + b"\x01")
    return h.hexdigest()[:16]


def mapping_key(skill: str, fingerprint: str) -> str:
    text = f"v{MAPPING_VERSION}\x00{normalize_skill(skill)}\x00{fingerprint}"
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def literal_mentions(skill: str, catalog: Catalog) -> list[str]:
    """Ids of the rows whose evidence text contains the skill's name as whole
    words, case ignored ("Java" is not found in "JavaScript", nor "C" in
    "C++" or "C#"). A text search,
    so the same rows every run; the model is told to cite them unless the text
    says the skill was not used."""
    name = _fold(skill)
    if not name:
        return []
    found = re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9+#])")
    return [row.id for row in catalog.rows if found.search(_fold(row.evidence))]


def user_prompt(skills: list[str], catalog: Catalog) -> str:
    rows = [
        {"id": r.id, "name": r.name, "kind": r.kind, "dates": r.dates, "evidence": r.evidence} for r in catalog.rows
    ]
    named = {skill: ids for skill in skills if (ids := literal_mentions(skill, catalog))}
    return json.dumps({"catalog": rows, "skills": skills, "named_in": named}, ensure_ascii=False, indent=1)


def quote_in_evidence(quote: Any, row: EvidenceRow) -> bool:
    """The one check on a cited row: its quote, with whitespace collapsed and
    case folded, is a non-empty part of that row's evidence text read the same way."""
    folded = _fold(quote) if isinstance(quote, str) else ""
    return bool(folded) and folded in _fold(row.evidence)


def _checked_rows(value: Any, catalog: Catalog) -> dict[str, str]:
    """Cited rows that pass: a known id with a quote found in that row's
    evidence. Each row once, in catalog order. Anything else (an unknown id,
    no quote, a quote that is not in the evidence, a bare id) is dropped."""
    by_id = catalog.by_id()
    kept: dict[str, str] = {}
    for item in value if isinstance(value, list) else []:
        row = by_id.get(item.get("id")) if isinstance(item, dict) and isinstance(item.get("id"), str) else None
        if row is not None and row.id not in kept and quote_in_evidence(item.get("quote"), row):
            kept[row.id] = re.sub(r"\s+", " ", item["quote"]).strip()
    return {r.id: kept[r.id] for r in catalog.rows if r.id in kept}


def validate_mapping(data: Any, skills: list[str], catalog: Catalog) -> list[SkillMapping]:
    """The model's reply, checked: rows without a real quote and unknown ids
    dropped, the caller's skill order kept, and a skill the reply left out
    marked as not mapped."""
    replies: dict[str, Any] = {}
    if isinstance(data, dict):
        for name, value in data.items():
            replies.setdefault(normalize_skill(str(name)), value)
    out: list[SkillMapping] = []
    for skill in skills:
        got = replies.get(normalize_skill(skill))
        if not isinstance(got, dict):
            out.append(SkillMapping(skill=skill, quotes={}, no_evidence=NO_MAPPING_NOTE, mapped=False))
            continue
        quotes = _checked_rows(got.get("rows"), catalog)
        note = re.sub(r"\s+", " ", str(got.get("no_evidence") or "")).strip()[:MAX_NOTE_CHARS]
        out.append(SkillMapping(skill=skill, quotes=quotes, no_evidence=note or ("" if quotes else NO_ROWS_NOTE)))
    return out


def _from_cache(entry: Any, skill: str, catalog: Catalog) -> SkillMapping | None:
    """A cached mapping, re-checked against today's evidence text. An entry
    with a row that no longer passes is not used: the skill is asked again."""
    if not isinstance(entry, dict) or not isinstance(entry.get("rows"), list):
        return None
    quotes = _checked_rows(entry["rows"], catalog)
    if len(quotes) != len(entry["rows"]):
        return None
    return SkillMapping(skill=skill, quotes=quotes, no_evidence=str(entry.get("no_evidence") or ""))


def _cached_mappings(skills: list[str], catalog: Catalog, cache: dict[str, Any]) -> dict[str, SkillMapping]:
    fingerprint = catalog_fingerprint(catalog)
    hits = ((s, _from_cache(cache.get(mapping_key(s, fingerprint)), s, catalog)) for s in skills)
    return {skill: hit for skill, hit in hits if hit is not None}


def pending_skills(skills: Iterable[str], catalog: Catalog, *, cache_path: Path | None = None) -> list[str]:
    """The skills with no cached mapping for this catalog: what a run would send to the model."""
    wanted = unique_skills(skills)
    cached = _cached_mappings(wanted, catalog, _read(cache_path or MAP_CACHE))
    return [s for s in wanted if s not in cached]


def _groups(skills: list[str]) -> list[list[str]]:
    """The skills of one call each: SKILLS_PER_CALL at a time, order kept."""
    return [skills[i : i + SKILLS_PER_CALL] for i in range(0, len(skills), SKILLS_PER_CALL)]


def predicted_cost(pending: list[str], catalog: Catalog, *, model: str | None = None) -> float | None:
    """Pre-call estimate for mapping `pending`, summed over its calls; 0 when
    nothing needs mapping, None when the model has no known price."""
    from job_tracker.pipeline.llm_apply import DEFAULT_MODEL, _predicted_call_cost

    costs = [
        _predicted_call_cost(model or DEFAULT_MODEL, SYSTEM_PROMPT, user_prompt(group, catalog), max_tokens=MAX_TOKENS)[0]
        for group in _groups(pending)
    ]
    return None if None in costs else float(sum(costs))


def _default_llm_call(model: str | None, client: Any) -> LLMCall:
    """The real mapping call. Any failure of the call or of reading its reply
    (a rejected request, a timeout, a reply that is not JSON) is raised as
    MappingError, so the script can report it in one line."""
    import anthropic

    from job_tracker.pipeline import llm_provider
    from job_tracker.pipeline.llm_apply import DEFAULT_MODEL, LLMApplyError, _call_and_parse_json

    name = model or DEFAULT_MODEL

    def call(system: str, user: str) -> tuple[dict[str, Any], float | None]:
        try:
            data, calls = _call_and_parse_json(
                system,
                user,
                model=name,
                client=client or llm_provider.client(timeout_s=CALL_TIMEOUT_S, error_cls=LLMApplyError),
                max_tokens=MAX_TOKENS,
                step=STEP,
                effort=EFFORT,
            )
        except (LLMApplyError, llm_provider.LLMProviderError, anthropic.APIError, json.JSONDecodeError) as exc:
            raise MappingError(f"the mapping call on {name} failed: {exc}") from exc
        costs = [c.cost_usd for c in calls if c.cost_usd is not None]
        return data, (sum(costs) if costs else None)

    return call


def map_skills(
    skills: Iterable[str],
    catalog: Catalog,
    *,
    model: str | None = None,
    client: Any = None,
    call_llm: LLMCall | None = None,
    cache_path: Path | None = None,
) -> MappingResult:
    """Supporting catalog rows for each skill, in the caller's order.

    Cached skills are answered from disk. The rest go to the model
    SKILLS_PER_CALL at a time; when every skill is cached no call is made.
    The cache is written after each call, so the skills already mapped are
    kept when a later call fails. Pass `call_llm` to replace the model call
    (tests do)."""
    path = cache_path or MAP_CACHE
    wanted = unique_skills(skills)
    cache = _read(path)
    fingerprint = catalog_fingerprint(catalog)
    found = _cached_mappings(wanted, catalog, cache)
    pending = [s for s in wanted if s not in found]
    result = MappingResult(mappings=[])
    call = call_llm or _default_llm_call(model, client)
    for group in _groups(pending):
        data, cost = call(SYSTEM_PROMPT, user_prompt(group, catalog))
        result.llm_calls += 1
        result.cost_usd += cost or 0.0
        for mapping in validate_mapping(data, group, catalog):
            found[mapping.skill] = mapping
            # A skill the reply left out is not cached: the next run asks again.
            if mapping.mapped:
                cache[mapping_key(mapping.skill, fingerprint)] = {
                    "skill": normalize_skill(mapping.skill),
                    "rows": [{"id": row_id, "quote": quote} for row_id, quote in mapping.quotes.items()],
                    "no_evidence": mapping.no_evidence,
                }
        _write(path, cache)
    result.mappings = [found[s] for s in wanted]
    return result


# --- A lead's skills ---------------------------------------------------------


def lead_skill_names(conn: sqlite3.Connection, job_key: str, *, required_only: bool = False) -> list[str]:
    """The lead's stored skill names: required first, then preferred, each
    group by category then name (the order RequiredSkills.docx lists them),
    with repeats removed."""
    sql = "SELECT canonical FROM lead_skills WHERE job_key = ?"
    if required_only:
        sql += " AND coalesce(importance, 'required') != 'preferred'"
    sql += (
        " ORDER BY CASE WHEN coalesce(importance, 'required') = 'preferred' THEN 1 ELSE 0 END,"
        " coalesce(category, ''), lower(canonical), id"
    )
    return unique_skills(row[0] for row in conn.execute(sql, (job_key,)).fetchall())


# --- The matrix --------------------------------------------------------------


def build_matrix(mappings: list[SkillMapping], catalog: Catalog) -> list[MatrixRow]:
    """One row per skill. A supporting catalog row counts in full, and is
    listed with the quote that earned it: Name ("quote")."""
    by_id = catalog.by_id()
    out: list[MatrixRow] = []
    for number, mapping in enumerate(mappings, 1):
        cited = [(by_id[i], quote) for i, quote in mapping.quotes.items() if i in by_id]
        months = months_of_experience(row for row, _ in cited)
        out.append(
            MatrixRow(
                number=number,
                skill=mapping.skill,
                months=months,
                years=years_of_experience(months, catalog.years_rounding),
                no_evidence=mapping.no_evidence,
                rows_counted="; ".join(f'{row.name} ("{quote}")' for row, quote in cited),
            )
        )
    return out


def format_table(rows: list[MatrixRow]) -> str:
    """The matrix as plain text, for the terminal."""
    width = max([len("Skills"), *(len(r.skill) for r in rows)])
    lines = [f"{'#':>3}  {'Skills':<{width}}  {'Months':>6}  {'Years':>5}  Part with no evidence | Rows counted"]
    for r in rows:
        lines.append(
            f"{r.number:>3}  {r.skill:<{width}}  {r.months:>6}  {r.years:>5}  "
            f"{r.no_evidence or '-'} | {r.rows_counted or '-'}"
        )
    return "\n".join(lines)


# --- .xlsx writer (standard library only) ------------------------------------

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_SHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_COLUMN_WIDTHS = (5, 36, 16, 16, 60, 60)
_STYLE_PLAIN, _STYLE_HEADER, _STYLE_WRAP = 0, 1, 2
# XML 1.0 has no way to write these control characters, escaped or not.
_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

_CONTENT_TYPES = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/xl/workbook.xml" ContentType="{_SHEET_TYPE}.sheet.main+xml"/>'
    f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_SHEET_TYPE}.worksheet+xml"/>'
    f'<Override PartName="/xl/styles.xml" ContentType="{_SHEET_TYPE}.styles+xml"/>'
    f'<Override PartName="/xl/sharedStrings.xml" ContentType="{_SHEET_TYPE}.sharedStrings+xml"/>'
    "</Types>"
)
_ROOT_RELS = (
    f'<Relationships xmlns="{_PKG_REL_NS}">'
    f'<Relationship Id="rId1" Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
    "</Relationships>"
)
_WORKBOOK = (
    f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
    "<bookViews><workbookView/></bookViews>"
    f'<sheets><sheet name="{escape(SHEET_NAME)}" sheetId="1" r:id="rId1"/></sheets>'
    "</workbook>"
)
_WORKBOOK_RELS = (
    f'<Relationships xmlns="{_PKG_REL_NS}">'
    f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
    f'<Relationship Id="rId2" Type="{_REL_NS}/styles" Target="styles.xml"/>'
    f'<Relationship Id="rId3" Type="{_REL_NS}/sharedStrings" Target="sharedStrings.xml"/>'
    "</Relationships>"
)
_STYLES = (
    f'<styleSheet xmlns="{_MAIN_NS}">'
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
    '<alignment vertical="top"/></xf>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">'
    '<alignment vertical="top" wrapText="1"/></xf>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
    '<alignment vertical="top" wrapText="1"/></xf>'
    "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


def _xml_text(value: str) -> str:
    return escape(_XML_INVALID_RE.sub("", value))


class _SharedStrings:
    """Each distinct text once; cells refer to it by position."""

    def __init__(self) -> None:
        self.index: dict[str, int] = {}
        self.uses = 0

    def add(self, text: str) -> int:
        self.uses += 1
        return self.index.setdefault(text, len(self.index))

    def xml(self) -> str:
        items = "".join(f'<si><t xml:space="preserve">{_xml_text(t)}</t></si>' for t in self.index)
        return f'<sst xmlns="{_MAIN_NS}" count="{self.uses}" uniqueCount="{len(self.index)}">{items}</sst>'


def _sheet_xml(table: list[list[Any]], strings: _SharedStrings) -> str:
    lines = []
    for r, values in enumerate(table, 1):
        cells = []
        for c, value in enumerate(values):
            ref = f"{chr(ord('A') + c)}{r}"
            if isinstance(value, int) and not isinstance(value, bool):
                cells.append(f'<c r="{ref}" s="{_STYLE_PLAIN}"><v>{value}</v></c>')
            else:
                style = _STYLE_HEADER if r == 1 else _STYLE_WRAP
                cells.append(f'<c r="{ref}" s="{style}" t="s"><v>{strings.add(str(value))}</v></c>')
        lines.append(f'<row r="{r}">{"".join(cells)}</row>')
    cols = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(_COLUMN_WIDTHS, 1)
    )
    last = f"{chr(ord('A') + len(HEADERS) - 1)}{len(table)}"
    return (
        f'<worksheet xmlns="{_MAIN_NS}">'
        f'<dimension ref="A1:{last}"/>'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        '<sheetFormatPr defaultRowHeight="15"/>'
        f"<cols>{cols}</cols>"
        f"<sheetData>{''.join(lines)}</sheetData>"
        "</worksheet>"
    )


def write_xlsx(rows: list[MatrixRow], out_path: Path) -> Path:
    """Write the matrix as a one-sheet workbook. Months, years and the row
    number are stored as numbers; everything else as text."""
    table: list[list[Any]] = [list(HEADERS)]
    table += [[r.number, r.skill, r.months, r.years, r.no_evidence, r.rows_counted] for r in rows]
    strings = _SharedStrings()
    sheet = _sheet_xml(table, strings)
    parts = {
        "[Content_Types].xml": _CONTENT_TYPES,
        "_rels/.rels": _ROOT_RELS,
        "xl/workbook.xml": _WORKBOOK,
        "xl/_rels/workbook.xml.rels": _WORKBOOK_RELS,
        "xl/styles.xml": _STYLES,
        "xl/sharedStrings.xml": strings.xml(),
        "xl/worksheets/sheet1.xml": sheet,
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            # A fixed timestamp: the same matrix always gives the same file.
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, (_XML_HEAD + body).encode("utf-8"))
    return out_path
