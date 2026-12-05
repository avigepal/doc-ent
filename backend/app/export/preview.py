"""A look at a made file before it is downloaded: Word, Excel, PDF and text files as one safe HTML page.

Everything from the file is escaped (Word and Excel are read cell by cell and paragraph by paragraph,
PDF pages become pictures), and the page is served with a policy that allows no scripts and no outside
requests, so a file's content cannot do anything in the browser.
"""

from __future__ import annotations

import base64
from html import escape
from pathlib import Path

MAX_PDF_PAGES = 10
MAX_SHEET_ROWS = 200
MAX_SHEET_COLUMNS = 30
MAX_TEXT_CHARS = 200_000
MAX_WORD_BLOCKS = 2_000

# No scripts, no outside requests: only the inline styles and data: pictures this module writes.
CONTENT_SECURITY_POLICY = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"

_STYLE = """
body { font: 14px/1.55 system-ui, sans-serif; color: #1d1c1a; background: #fffefb; margin: 0; padding: 24px 28px; }
h1, h2, h3, h4 { line-height: 1.25; margin: 1.1em 0 .4em; }
h1 { font-size: 22px; } h2 { font-size: 18px; } h3 { font-size: 16px; } h4 { font-size: 14px; }
p { margin: .4em 0; } ul, ol { margin: .3em 0 .6em 1.4em; padding: 0; }
table { border-collapse: collapse; margin: .6em 0; font-size: 13px; }
td, th { border: 1px solid #ddd8cc; padding: 4px 8px; text-align: left; vertical-align: top; }
th { background: #ece9e1; }
.sheet { font-weight: 600; margin-top: 1.2em; }
.note { color: #66635c; font-size: 12px; margin-top: 1em; }
img.page { display: block; max-width: 100%; margin: 0 auto 16px; border: 1px solid #ddd8cc; }
pre { white-space: pre-wrap; font: 13px/1.5 ui-monospace, monospace; }
"""


def _page(body: str, title: str) -> str:
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{escape(title)}</title>"
        f"<style>{_STYLE}</style></head><body>{body}</body></html>"
    )


def _note(text: str) -> str:
    return f"<p class='note'>{escape(text)}</p>"


# ---------- Word ----------


def _word_html(path: Path) -> str:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(path)
    out: list[str] = []
    open_list = ""
    blocks = 0

    def close_list() -> None:
        nonlocal open_list
        if open_list:
            out.append(f"</{open_list}>")
            open_list = ""

    for child in document.element.body.iterchildren():
        blocks += 1
        if blocks > MAX_WORD_BLOCKS:
            close_list()
            out.append(_note("The rest of the document is not shown here. Download it to see everything."))
            break
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "tbl":
            close_list()
            table = Table(child, document)
            rows = []
            for r, row in enumerate(table.rows):
                cell = "th" if r == 0 else "td"
                rows.append("<tr>" + "".join(f"<{cell}>{escape(c.text)}</{cell}>" for c in row.cells) + "</tr>")
            out.append("<table>" + "".join(rows) + "</table>")
            continue
        if tag != "p":
            continue
        paragraph = Paragraph(child, document)
        text = paragraph.text
        style = paragraph.style.name if paragraph.style is not None else ""
        kind = "ol" if style.startswith("List Number") else "ul" if style.startswith("List") else ""
        if kind:
            if open_list != kind:
                close_list()
                out.append(f"<{kind}>")
                open_list = kind
            out.append(f"<li>{escape(text)}</li>")
            continue
        close_list()
        if not text.strip():
            continue
        if style == "Title":
            out.append(f"<h1>{escape(text)}</h1>")
        elif style.startswith("Heading"):
            level = style.rsplit(" ", 1)[-1]
            level = min(int(level) + 1, 4) if level.isdigit() else 2
            out.append(f"<h{level}>{escape(text)}</h{level}>")
        else:
            out.append(f"<p>{escape(text)}</p>")
    close_list()
    return "".join(out)


# ---------- Excel ----------


def _sheet_html(path: Path) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    out: list[str] = []
    for sheet in workbook.worksheets:
        out.append(f"<p class='sheet'>{escape(sheet.title)}</p>")
        rows = []
        cut = False
        for r, row in enumerate(sheet.iter_rows(values_only=True)):
            if r >= MAX_SHEET_ROWS:
                cut = True
                break
            cell = "th" if r == 0 else "td"
            values = ["" if v is None else str(v) for v in row[:MAX_SHEET_COLUMNS]]
            rows.append("<tr>" + "".join(f"<{cell}>{escape(v)}</{cell}>" for v in values) + "</tr>")
        out.append("<table>" + "".join(rows) + "</table>" if rows else _note("This sheet is empty."))
        if cut:
            out.append(_note(f"Only the first {MAX_SHEET_ROWS} rows are shown."))
    workbook.close()
    return "".join(out)


# ---------- PDF ----------


def _pdf_html(path: Path) -> str:
    import fitz

    document = fitz.open(path)
    out = []
    for number, page in enumerate(document):
        if number >= MAX_PDF_PAGES:
            out.append(_note(f"Only the first {MAX_PDF_PAGES} of {document.page_count} pages are shown."))
            break
        picture = page.get_pixmap(matrix=fitz.Matrix(1.3, 1.3)).tobytes("png")
        encoded = base64.b64encode(picture).decode("ascii")
        out.append(f"<img class='page' alt='Page {number + 1}' src='data:image/png;base64,{encoded}'>")
    document.close()
    return "".join(out)


# ---------- everything else ----------


def _text_html(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    more = _note("Only the start of the file is shown.") if len(text) > MAX_TEXT_CHARS else ""
    return f"<pre>{escape(text[:MAX_TEXT_CHARS])}</pre>{more}"


def preview_html(path: Path, fmt: str) -> str:
    """The file as a self-contained HTML page. Raises ValueError for a format that can't be shown."""
    fmt = fmt.lower()
    if fmt == "docx":
        body = _word_html(path)
    elif fmt == "xlsx":
        body = _sheet_html(path)
    elif fmt == "pdf":
        body = _pdf_html(path)
    elif fmt in ("md", "txt", "csv", "json", "html"):
        body = _text_html(path)
    else:
        raise ValueError(f"a {fmt} file can't be previewed")
    return _page(body or _note("The file is empty."), path.name)
