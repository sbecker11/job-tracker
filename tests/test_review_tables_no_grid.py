"""Review-document tables are drawn without a grid (2026-12-18)."""

from docx import Document

from job_tracker.pipeline.llm_apply import _add_table


def test_review_tables_have_no_grid_borders():
    doc = Document()
    _add_table(doc, headers=("Skill", "Years"), rows=[("Java", "12")])
    (table,) = doc.tables
    assert table.style.name == "Normal Table"
    assert table._tbl.tblPr.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tblBorders") is None
    assert [c.text for c in table.rows[0].cells] == ["Skill", "Years"]
    assert table.rows[0].cells[0].paragraphs[0].runs[0].bold
