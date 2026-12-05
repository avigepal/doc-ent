"""Made files shown before download: everything escaped, nothing that can run."""

from docx import Document
from openpyxl import Workbook

from app.export.preview import CONTENT_SECURITY_POLICY, preview_html


def test_a_word_file_is_shown_with_its_text_escaped(tmp_path):
    document = Document()
    document.add_heading("Offer <b>", 1)
    document.add_paragraph("<script>alert(1)</script> salary 50000")
    document.add_paragraph("one", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Item"
    table.rows[1].cells[0].text = "Pen"
    document.save(tmp_path / "a.docx")
    html = preview_html(tmp_path / "a.docx", "docx")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<h2>Offer &lt;b&gt;</h2>" in html and "<li>one</li>" in html and "<th>Item</th>" in html


def test_an_excel_file_becomes_a_table(tmp_path):
    book = Workbook()
    book.active.append(["Item", "Price"])
    book.active.append(["=HYPERLINK(1)", 10])
    book.save(tmp_path / "a.xlsx")
    html = preview_html(tmp_path / "a.xlsx", "xlsx")
    assert "<th>Item</th>" in html and "<td>10</td>" in html


def test_the_policy_allows_no_scripts_and_no_outside_requests():
    assert "default-src 'none'" in CONTENT_SECURITY_POLICY and "script" not in CONTENT_SECURITY_POLICY


def test_an_unknown_format_is_refused(tmp_path):
    (tmp_path / "a.zip").write_bytes(b"x")
    try:
        preview_html(tmp_path / "a.zip", "zip")
    except ValueError:
        return
    raise AssertionError("expected ValueError")
