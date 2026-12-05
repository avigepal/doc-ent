"""Plain styling requests: read from the words, applied to exactly what was named."""

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook

from app.editing.plain_style import StyleAsk, parse_style, style_docx, style_xlsx


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Make the heading dark red", StyleAsk("headings", color="8B0000")),
        ("Make the salary line bold", StyleAsk("match", "salary", bold=True)),
        ("Change the whole document font to Georgia size 14", StyleAsk("all", font="Georgia", size=14)),
        ("Make the header row bold with a yellow fill", StyleAsk("header", bold=True, fill="FFFF00")),
        ("Make the Price column italic", StyleAsk("column", "Price", italic=True)),
        ("Highlight the Pad row in yellow", StyleAsk("match", "Pad", fill="FFFF00")),
        ("use Arial", StyleAsk("all", font="Arial")),
    ],
)
def test_plain_requests_are_read(text, expected):
    assert parse_style(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Make the heading dark red and shorten the introduction",
        "Change the price of Pad to 35",
        "Replace Monday with Friday",
        "Format the Price column as currency",
        "make it bold",
        "Make the report better",
        "Rewrite the title",
    ],
)
def test_anything_more_is_left_to_the_model(text):
    assert parse_style(text) is None


def test_only_the_named_line_of_a_word_file_changes(tmp_path):
    document = Document()
    document.add_heading("Offer", 1)
    document.add_paragraph("The salary is 50000.")
    document.add_paragraph("Start date is 1 June.")
    document.save(tmp_path / "a.docx")
    assert style_docx(tmp_path / "a.docx", tmp_path / "b.docx", parse_style("Make the salary line bold")) == 1
    result = Document(tmp_path / "b.docx").paragraphs
    assert [p.text for p in result] == ["Offer", "The salary is 50000.", "Start date is 1 June."]
    assert [r.bold for p in result for r in p.runs] == [None, True, None]
    assert all(r.font.name is None for p in result for r in p.runs)


def test_the_whole_document_font_and_size(tmp_path):
    document = Document()
    document.add_heading("Offer", 1)
    document.add_paragraph("Body")
    document.add_table(rows=1, cols=1).rows[0].cells[0].text = "Cell"
    document.save(tmp_path / "a.docx")
    assert style_docx(tmp_path / "a.docx", tmp_path / "b.docx", parse_style("Change the whole document font to Georgia size 14")) == 3
    runs = [r for p in Document(tmp_path / "b.docx").paragraphs for r in p.runs]
    assert {(r.font.name, r.font.size.pt) for r in runs} == {("Georgia", 14.0)}


def test_an_excel_header_row_gets_bold_and_a_fill_and_values_stay(tmp_path):
    book = Workbook()
    for row in (["Item", "Price"], ["Pen", 10]):
        book.active.append(row)
    book.save(tmp_path / "a.xlsx")
    assert style_xlsx(tmp_path / "a.xlsx", tmp_path / "b.xlsx", parse_style("Make the header row bold with a yellow fill")) == 2
    sheet = load_workbook(tmp_path / "b.xlsx").active
    assert sheet["A1"].font.b and sheet["B1"].fill.fgColor.rgb.endswith("FFFF00")
    assert not sheet["A2"].font.b and sheet["B2"].value == 10


def test_nothing_found_saves_nothing(tmp_path):
    book = Workbook()
    book.active.append(["Item"])
    book.save(tmp_path / "a.xlsx")
    assert style_xlsx(tmp_path / "a.xlsx", tmp_path / "b.xlsx", StyleAsk("column", "Price", bold=True)) == 0
    assert not (tmp_path / "b.xlsx").exists()
