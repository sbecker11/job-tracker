"""Generated documents open without Word's page-wide drawing grid (2026-12-18).

Table borders stay: only View → Gridlines' graph-paper grid is suppressed.
"""

from docx import Document
from docx.oxml.ns import qn

from job_tracker.pipeline.letter_style import apply_template_styles, hide_drawing_grid
from job_tracker.pipeline.llm_apply import _add_table


def _grid_settings(doc) -> dict[str, str]:
    settings = doc.settings.element
    return {
        tag: settings.find(qn(f"w:{tag}")).get(qn("w:val"))
        for tag in ("displayHorizontalDrawingGridEvery", "displayVerticalDrawingGridEvery")
    }


def test_hide_drawing_grid_sets_both_directions_to_zero_in_schema_order():
    doc = Document()
    hide_drawing_grid(doc)
    hide_drawing_grid(doc)  # idempotent
    assert _grid_settings(doc) == {"displayHorizontalDrawingGridEvery": "0", "displayVerticalDrawingGridEvery": "0"}
    names = [el.tag.split("}")[1] for el in doc.settings.element]
    assert names.count("displayHorizontalDrawingGridEvery") == 1
    i = names.index("displayHorizontalDrawingGridEvery")
    assert names[i + 1 : i + 3] == ["displayVerticalDrawingGridEvery", "characterSpacingControl"]


def test_template_styled_documents_hide_the_grid_too():
    doc = Document()
    apply_template_styles(doc)
    assert set(_grid_settings(doc).values()) == {"0"}


def test_review_tables_keep_their_borders():
    doc = Document()
    _add_table(doc, headers=("Skill", "Years"), rows=[("Java", "12")])
    assert doc.tables[0].style.name == "Table Grid"
