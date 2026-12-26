"""Runtime tests for the office verbs (PDF / Word / PowerPoint / Excel).

Every verb is exercised against real files in a temp dir, including the
honest-error paths: unknown actions and empty inputs must not produce a
placeholder file or a fake success message.
"""

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("docx")
pytest.importorskip("pptx")
pytest.importorskip("openpyxl")
try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = pytest.importorskip("PyPDF2").PdfReader

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from actions import docx_tools, office_generator, pdf_tools
from actions.docx_tools import word_document
from actions.office_builder import create_presentation, create_spreadsheet
from actions.pdf_tools import create_pdf


@pytest.fixture(autouse=True)
def _no_ai_synthesis(monkeypatch):
    monkeypatch.setattr(pdf_tools, "synthesize_deep_report", lambda *a, **k: "")


def _pdf_text(path):
    return "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)


def _make_pdf(tmp_path, name, text):
    out = tmp_path / name
    result = create_pdf({
        "action": "create", "title": name, "content": text,
        "output_path": str(out), "auto_open": False,
    })
    assert result.startswith("PDF created:"), result
    return out


def _make_docx(tmp_path, name="doc.docx", text="Alpha beta"):
    out = tmp_path / name
    result = word_document({
        "action": "create", "title": "Doc", "content": text,
        "output_path": str(out), "open_after": False,
    })
    assert result.startswith("Word document created:"), result
    return out


# ---------------------------------------------------------------------------
# PDF create / letter / report / convert
# ---------------------------------------------------------------------------

def test_pdf_create_escapes_angle_brackets(tmp_path):
    out = tmp_path / "a.pdf"
    result = create_pdf({
        "action": "create", "title": "Angles",
        "content": "Check that a < b & c > d, with **bold** text.",
        "output_path": str(out), "auto_open": False,
    })
    assert result.startswith("PDF created:")
    assert "a < b" in _pdf_text(out)


def test_pdf_create_letter_and_report(tmp_path):
    letter = tmp_path / "letter.pdf"
    result = create_pdf({
        "action": "create_letter", "title": "Letter", "recipient": "Bob <b>",
        "body": "Hello there.", "output_path": str(letter), "auto_open": False,
    })
    assert result.startswith("PDF created:")
    assert "Hello there." in _pdf_text(letter)

    report = tmp_path / "report.pdf"
    result = create_pdf({
        "action": "create_report", "title": "Quarterly",
        "sections": [{"heading": "Summary", "body": "All good.", "bullets": ["One"]}],
        "output_path": str(report), "auto_open": False,
    })
    assert result.startswith("PDF created:")
    assert "All good." in _pdf_text(report)


def test_pdf_empty_and_unknown_never_fake_success(tmp_path):
    out = tmp_path / "empty.pdf"
    result = create_pdf({"action": "create", "title": "Empty",
                         "output_path": str(out), "auto_open": False})
    assert "No content" in result and not out.exists()

    result = create_pdf({"action": "frobnicate", "title": "X", "content": "hi",
                         "output_path": str(out), "auto_open": False})
    assert "Unknown PDF action" in result and not out.exists()

    result = create_pdf({"action": "create_letter", "title": "L",
                         "output_path": str(out), "auto_open": False})
    assert "letter body" in result and not out.exists()

    result = create_pdf({"action": "deep_report", "title": "Deep",
                         "output_path": str(out), "auto_open": False})
    assert "unavailable" in result and not out.exists()


@pytest.mark.parametrize("ext,content,needle", [
    ("txt", "plain hello world", "plain hello"),
    ("md", "# Heading\n\nmarkdown body", "markdown body"),
    ("rst", "Title\n=====\n\nrst body", "rst body"),
    ("log", "2026-01-01 log line", "log line"),
])
def test_pdf_convert_text_types(tmp_path, ext, content, needle):
    src = tmp_path / f"in.{ext}"
    src.write_text(content, encoding="utf-8")
    out = tmp_path / f"out-{ext}.pdf"
    result = create_pdf({"action": "convert", "title": "C", "file_path": str(src),
                         "output_path": str(out), "auto_open": False})
    assert result.startswith("PDF created:"), result
    assert needle in _pdf_text(out)


def test_pdf_convert_docx_and_errors(tmp_path):
    src = _make_docx(tmp_path, text="Convert me please")
    out = tmp_path / "converted.pdf"
    result = create_pdf({"action": "convert", "title": "C", "file_path": str(src),
                         "output_path": str(out), "auto_open": False})
    assert result.startswith("PDF created:")
    assert "Convert me" in _pdf_text(out)

    # No file_path: explicit error, no placeholder PDF.
    missing_out = tmp_path / "nope.pdf"
    result = create_pdf({"action": "convert", "title": "C",
                         "output_path": str(missing_out), "auto_open": False})
    assert "file_path" in result and not missing_out.exists()

    result = create_pdf({"action": "convert", "title": "C",
                         "file_path": str(tmp_path / "ghost.txt"),
                         "output_path": str(missing_out), "auto_open": False})
    assert "File not found" in result and not missing_out.exists()

    xlsx = tmp_path / "book.xlsx"
    xlsx.write_bytes(b"not a real workbook")
    result = create_pdf({"action": "convert", "title": "C", "file_path": str(xlsx),
                         "output_path": str(missing_out), "auto_open": False})
    assert "Unsupported source type" in result and not missing_out.exists()

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    result = create_pdf({"action": "convert", "title": "C", "file_path": str(empty),
                         "output_path": str(missing_out), "auto_open": False})
    assert "empty" in result and not missing_out.exists()


# ---------------------------------------------------------------------------
# PDF merge / extract
# ---------------------------------------------------------------------------

def test_pdf_merge_real_pages_in_order(tmp_path):
    a = _make_pdf(tmp_path, "a.pdf", "First document body")
    b = _make_pdf(tmp_path, "b.pdf", "Second document body")
    out = tmp_path / "merged.pdf"
    result = create_pdf({"action": "merge", "title": "Merged",
                         "file_paths": [str(a), str(b)],
                         "output_path": str(out), "auto_open": False})
    assert result.startswith("PDF merged (2 pages from 2 files)"), result
    text = _pdf_text(out)
    assert text.index("First document") < text.index("Second document")

    # assemble is an alias for merge.
    out2 = tmp_path / "assembled.pdf"
    result = create_pdf({"action": "assemble", "title": "Merged",
                         "file_paths": [str(b), str(a)],
                         "output_path": str(out2), "auto_open": False})
    assert result.startswith("PDF merged"), result
    text = _pdf_text(out2)
    assert text.index("Second document") < text.index("First document")


def test_pdf_merge_errors(tmp_path):
    a = _make_pdf(tmp_path, "a.pdf", "Only one")
    out = tmp_path / "merged.pdf"
    result = create_pdf({"action": "merge", "file_paths": [str(a)],
                         "output_path": str(out), "auto_open": False})
    assert "at least two" in result and not out.exists()

    result = create_pdf({"action": "merge",
                         "file_paths": [str(a), str(tmp_path / "ghost.pdf")],
                         "output_path": str(out), "auto_open": False})
    assert "File not found" in result and not out.exists()

    txt = tmp_path / "notes.txt"
    txt.write_text("hi", encoding="utf-8")
    result = create_pdf({"action": "merge", "file_paths": [str(a), str(txt)],
                         "output_path": str(out), "auto_open": False})
    assert "only accepts .pdf" in result and not out.exists()

    b = _make_pdf(tmp_path, "b.pdf", "Other")
    result = create_pdf({"action": "merge", "file_paths": [str(a), str(b)],
                         "output_path": str(a), "auto_open": False})
    assert "must differ" in result


def test_pdf_extract_pages_and_text(tmp_path):
    a = _make_pdf(tmp_path, "a.pdf", "Page one body")
    b = _make_pdf(tmp_path, "b.pdf", "Page two body")
    merged = tmp_path / "merged.pdf"
    assert create_pdf({"action": "merge", "file_paths": [str(a), str(b)],
                       "output_path": str(merged), "auto_open": False}).startswith("PDF merged")

    out = tmp_path / "page2.pdf"
    result = create_pdf({"action": "extract_pages", "file_path": str(merged),
                         "pages": "2", "output_path": str(out), "auto_open": False})
    assert result.startswith("PDF pages extracted (pages 2)"), result
    assert len(PdfReader(str(out)).pages) == 1
    assert "Page two" in _pdf_text(out)
    assert "Page one" not in _pdf_text(out)

    # Range + list forms, and the bare "extract" alias with pages.
    out = tmp_path / "both.pdf"
    result = create_pdf({"action": "extract", "file_path": str(merged),
                         "pages": [1, "2"], "output_path": str(out), "auto_open": False})
    assert result.startswith("PDF pages extracted"), result
    assert len(PdfReader(str(out)).pages) == 2

    txt = tmp_path / "text.txt"
    result = create_pdf({"action": "extract_text", "file_path": str(merged),
                         "output_path": str(txt), "auto_open": False})
    assert result.startswith("Text extracted"), result
    assert "Page one" in txt.read_text(encoding="utf-8")

    # Errors: out of range, no selection, missing file.
    bad = tmp_path / "bad.pdf"
    result = create_pdf({"action": "extract_pages", "file_path": str(merged),
                         "pages": "3-9", "output_path": str(bad), "auto_open": False})
    assert "out of range" in result and not bad.exists()

    result = create_pdf({"action": "extract_pages", "file_path": str(merged),
                         "output_path": str(bad), "auto_open": False})
    assert "specify which pages" in result and not bad.exists()

    result = create_pdf({"action": "extract_pages",
                         "output_path": str(bad), "auto_open": False})
    assert "file_path" in result and not bad.exists()


# ---------------------------------------------------------------------------
# Word verbs
# ---------------------------------------------------------------------------

def test_word_create_letter_report_read_extract(tmp_path):
    doc = _make_docx(tmp_path)
    assert "Alpha beta" in word_document({"action": "read", "file_path": str(doc)})

    letter = tmp_path / "letter.docx"
    result = word_document({"action": "letter", "title": "L", "recipient": "Bob",
                            "body": "Dear Bob body", "output_path": str(letter),
                            "open_after": False})
    assert result.startswith("Word document created:")
    assert "Dear Bob body" in word_document({"action": "read", "file_path": str(letter)})

    report = tmp_path / "report.docx"
    result = word_document({"action": "report", "title": "R",
                            "sections": [{"heading": "Head", "body": "Report body"}],
                            "output_path": str(report), "open_after": False})
    assert result.startswith("Word document created:")
    text = word_document({"action": "read", "file_path": str(report)})
    assert "# Head" in text and "Report body" in text

    txt = tmp_path / "extracted.txt"
    result = word_document({"action": "extract", "file_path": str(doc),
                            "output_path": str(txt)})
    assert result.startswith("Text extracted")
    assert "Alpha beta" in txt.read_text(encoding="utf-8")


def test_word_create_ignores_existing_file_path(tmp_path):
    existing = _make_docx(tmp_path, text="Old content")
    out = tmp_path / "fresh.docx"
    result = word_document({"action": "create", "title": "Fresh",
                            "file_path": str(existing), "content": "New content",
                            "output_path": str(out), "open_after": False})
    assert result.startswith("Word document created:")
    text = word_document({"action": "read", "file_path": str(out)})
    assert "New content" in text and "Old content" not in text


def test_word_edit_verbs(tmp_path):
    doc = _make_docx(tmp_path)

    appended = tmp_path / "appended.docx"
    result = word_document({"action": "append", "file_path": str(doc),
                            "content": "Gamma delta", "output_path": str(appended),
                            "open_after": False})
    assert result.startswith("Word document updated:")
    text = word_document({"action": "read", "file_path": str(appended)})
    assert "Alpha beta" in text and "Gamma delta" in text

    replaced = tmp_path / "replaced.docx"
    result = word_document({"action": "replace", "file_path": str(doc),
                            "find": "Alpha", "replace": "Omega",
                            "output_path": str(replaced), "open_after": False})
    assert result.startswith("Word document updated:")
    assert "Omega beta" in word_document({"action": "read", "file_path": str(replaced)})

    result = word_document({"action": "replace_text", "file_path": str(doc),
                            "find": "NotPresent", "replace": "X",
                            "output_path": str(tmp_path / "none.docx"),
                            "open_after": False})
    assert "No matching text" in result

    headed = tmp_path / "headed.docx"
    result = word_document({"action": "heading", "file_path": str(doc),
                            "heading": "New Section", "level": "bogus",
                            "output_path": str(headed), "open_after": False})
    assert result.startswith("Word document updated:")
    assert "# New Section" in word_document({"action": "read", "file_path": str(headed)})

    bulleted = tmp_path / "bulleted.docx"
    result = word_document({"action": "bullets", "file_path": str(doc),
                            "bullets": ["first item", "second item"],
                            "output_path": str(bulleted), "open_after": False})
    assert result.startswith("Word document updated:")
    text = word_document({"action": "read", "file_path": str(bulleted)})
    assert "first item" in text and "second item" in text


def test_word_replace_split_runs_table_and_header(tmp_path):
    src = tmp_path / "split.docx"
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("Al")
    para.add_run("pha in runs")
    table = doc.add_table(rows=1, cols=1)
    table.rows[0].cells[0].text = "Alpha in table"
    doc.sections[0].header.paragraphs[0].text = "Alpha header"
    doc.save(src)

    out = tmp_path / "split-out.docx"
    result = word_document({"action": "replace_text", "file_path": str(src),
                            "replacements": {"Alpha": "Omega"},
                            "output_path": str(out), "open_after": False})
    assert result.startswith("Word document updated:"), result
    edited = Document(out)
    assert "Omega in runs" in edited.paragraphs[0].text
    assert "Omega in table" in edited.tables[0].rows[0].cells[0].text
    assert "Omega header" in edited.sections[0].header.paragraphs[0].text


def test_word_reformat_restores_headings(tmp_path):
    src = tmp_path / "styled.docx"
    doc = Document()
    doc.add_heading("Big Heading", level=1)
    doc.add_paragraph("Body text")
    doc.save(src)

    out = tmp_path / "reformatted.docx"
    result = word_document({"action": "reformat", "file_path": str(src),
                            "title": "Reformatted", "output_path": str(out),
                            "open_after": False})
    assert result.startswith("Word document created:")
    styles = [(p.style.name, p.text) for p in Document(out).paragraphs]
    assert ("Heading 1", "Big Heading") in styles
    assert all(not text.startswith("#") for _, text in styles)


def test_word_errors_and_open(tmp_path, monkeypatch):
    doc = _make_docx(tmp_path)

    for action in ("read", "extract_text", "append", "replace_text",
                   "add_heading", "add_bullets", "reformat", "open"):
        result = word_document({"action": action})
        assert "file_path" in result, (action, result)

    result = word_document({"action": "frobnicate", "file_path": str(doc)})
    assert "Unknown Word action" in result

    empty_append = tmp_path / "empty-append.docx"
    result = word_document({"action": "append", "file_path": str(doc),
                            "output_path": str(empty_append), "open_after": False})
    assert "Nothing to append" in result and not empty_append.exists()

    result = word_document({"action": "open", "file_path": str(tmp_path / "ghost.docx")})
    assert "File not found" in result

    monkeypatch.setattr(docx_tools, "_open_file", lambda path: True)
    assert "Opened" in word_document({"action": "open", "file_path": str(doc)})
    monkeypatch.setattr(docx_tools, "_open_file", lambda path: False)
    assert "Could not open" in word_document({"action": "open", "file_path": str(doc)})


# ---------------------------------------------------------------------------
# PowerPoint speaker notes
# ---------------------------------------------------------------------------

def test_presentation_notes_go_to_notes_slide_not_visible(tmp_path):
    slides = [
        {"title": "Section", "bullets": ["one"], "notes": "SECRETNOTE1"},
        {"title": "Split", "bullets": ["a", "b", "c"], "notes": "SECRETNOTE2"},
        {"title": "Content", "bullets": ["a", "b", "c"], "notes": "SECRETNOTE3"},
    ]
    out = tmp_path / "deck.pptx"
    result = create_presentation({"title": "Deck", "slides": slides,
                                  "output_path": str(out), "auto_open": False})
    assert result.startswith("Presentation created:")
    prs = Presentation(str(out))
    assert len(prs.slides) == 4  # title slide + 3 content slides
    for slide, spec in zip(list(prs.slides)[1:], slides):
        visible = " ".join(
            shape.text_frame.text for shape in slide.shapes if shape.has_text_frame
        )
        assert spec["notes"] not in visible
        assert slide.has_notes_slide
        assert slide.notes_slide.notes_text_frame.text == spec["notes"]


def test_presentation_outline_and_empty_error(tmp_path):
    out = tmp_path / "outline.pptx"
    result = create_presentation({
        "title": "Deck",
        "outline": "First slide\n- point one\n\nSecond slide\n- point two",
        "output_path": str(out), "auto_open": False,
    })
    assert result.startswith("Presentation created:")
    assert len(Presentation(str(out)).slides) == 3

    empty = tmp_path / "empty.pptx"
    result = create_presentation({"title": "Deck", "output_path": str(empty),
                                  "auto_open": False})
    assert "No slides" in result and not empty.exists()


def test_presentation_generator_fallback_notes(tmp_path, monkeypatch):
    monkeypatch.setattr(office_generator, "_call_gemini_json", lambda *a, **k: None)
    out = tmp_path / "fallback.pptx"
    result = office_generator.generate_presentation_from_prompt(
        "create a presentation about testing", auto_open=False, output_path=str(out))
    assert result.startswith("Presentation created:")
    prs = Presentation(str(out))
    notes = [s.notes_slide.notes_text_frame.text
             for s in prs.slides if s.has_notes_slide]
    assert "Executive briefing" in notes


# ---------------------------------------------------------------------------
# Excel formulas / layout
# ---------------------------------------------------------------------------

def test_spreadsheet_title_row_layout_and_formulas(tmp_path):
    out = tmp_path / "book.xlsx"
    result = create_spreadsheet({
        "title": "Budget",
        "worksheets": [{
            "name": "Overview", "title": "Budget - Master Tracker",
            "headers": ["Item", "Planned", "Actual", "Variance"],
            "rows": [
                ["Operations", 5000, 4800, "=B4-C4"],
                ["Marketing", 3000, 3200, "=B5-C5"],
            ],
        }],
        "output_path": str(out), "auto_open": False,
    })
    assert result.startswith("Spreadsheet created:")
    ws = load_workbook(out).active
    assert ws["A1"].value == "Budget - Master Tracker"
    assert ws["A3"].value == "Item"          # headers on row 3
    assert ws["A4"].value == "Operations"    # first data row is row 4
    assert ws["D4"].value == "=B4-C4"        # formula references its own row
    assert ws["D5"].value == "=B5-C5"


def test_spreadsheet_generator_fallback_formulas_reference_own_row(tmp_path, monkeypatch):
    monkeypatch.setattr(office_generator, "_call_gemini_json", lambda *a, **k: None)
    out = tmp_path / "fallback.xlsx"
    result = office_generator.generate_spreadsheet_from_prompt(
        "create a budget tracker", auto_open=False, output_path=str(out))
    assert result.startswith("Spreadsheet created:")
    ws = load_workbook(out).active
    assert ws["A3"].value == "Item / Category"
    for row in range(4, 9):
        assert ws.cell(row=row, column=4).value == f"=B{row}-C{row}", row
        planned = ws.cell(row=row, column=2).value
        actual = ws.cell(row=row, column=3).value
        assert isinstance(planned, (int, float)) and isinstance(actual, (int, float))


def test_spreadsheet_empty_error_and_duplicate_sheet_names(tmp_path):
    empty = tmp_path / "empty.xlsx"
    result = create_spreadsheet({"title": "Book", "output_path": str(empty),
                                 "auto_open": False})
    assert "No worksheet data" in result and not empty.exists()

    out = tmp_path / "dupes.xlsx"
    result = create_spreadsheet({
        "title": "Book",
        "worksheets": [
            {"name": "Data", "headers": ["A"], "rows": [[1]]},
            {"name": "Data", "headers": ["B"], "rows": [[2]]},
        ],
        "output_path": str(out), "auto_open": False,
    })
    assert result.startswith("Spreadsheet created:")
    assert load_workbook(out).sheetnames == ["Data", "Data_2"]
