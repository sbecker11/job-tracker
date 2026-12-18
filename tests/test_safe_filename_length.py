"""Folder/file names are capped so macOS never rejects them (2026-12-18)."""

from job_tracker.pipeline.llm_apply import _MAX_NAME_CHARS, _job_folder, _safe_filename

SENTENCE = (
    "I'm reaching out because a new project has just come across my desk, and your background caught my eye at "
    "first glance. A client of mine is looking for a Software Developer to support them for an onsite contract in "
    "Pleasont Grove, UT. If you're interested in learning more, feel free to book a time with me directly!"
)


def test_short_names_are_unchanged():
    assert _safe_filename("Senior Data Engineer") == "Senior_Data_Engineer"
    exact = "x" * _MAX_NAME_CHARS
    assert _safe_filename(exact) == exact


def test_long_names_are_capped_stable_and_distinct():
    a = _safe_filename(SENTENCE)
    assert len(a) <= _MAX_NAME_CHARS
    assert a == _safe_filename(SENTENCE)
    assert a != _safe_filename(SENTENCE + " Thanks!")


def test_multibyte_names_stay_under_the_byte_limit():
    assert len(_safe_filename("é" * 300).encode("utf-8")) <= 255


def test_job_folder_for_a_sentence_title_can_be_created(tmp_path):
    folder = _job_folder(tmp_path, company="Best Regards,", title=SENTENCE)
    assert folder.is_dir()
