"""New Word, PDF and Excel files from a document spec the model writes.

The model never runs code. It fills in a spec: the title, a style (font, accent colour, body size) and an
ordered list of blocks (headings, paragraphs, bullet lists, numbered lists, tables, page breaks). This module
checks the spec against fixed limits and writes the file with fixed code (python-docx for Word, the existing
xlsx writer for Excel, pandoc and weasyprint for PDF). A spec that breaks a rule raises ValueError with a
message the model can act on; nothing is written.

Why not let the model write a script: the text it is asked to style comes from documents, and a document can
hold instructions. A spec can only hold text and style values, so there is nothing to run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.export.pandoc_export import _default_runner, export_markdown
from app.export.tables import Table, write_csv, write_xlsx

DOC_FORMATS = ("docx", "pdf", "xlsx", "csv")
BLOCK_TYPES = ("heading", "paragraph", "bullets", "numbered", "table", "page_break")
FONTS = ("Calibri", "Arial", "Georgia", "Times New Roman", "Cambria", "Verdana")
DEFAULT_FONT = "Calibri"
DEFAULT_ACCENT = "1F4E79"
BODY_SIZES = range(9, 15)

MAX_BLOCKS = 300
MAX_ROWS = 1000  # across all tables
MAX_COLUMNS = 12
MAX_ITEMS = 100
MAX_TEXT = 4000
MAX_TITLE = 200

_ACCENT = re.compile(r"^#?([0-9A-Fa-f]{6})$")


@dataclass(frozen=True)
class Block:
    kind: str
    text: str = ""
    level: int = 1
    items: tuple[str, ...] = ()
    headers: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    caption: str = ""


@dataclass(frozen=True)
class DocSpec:
    title: str
    fmt: str
    font: str
    accent: str  # six hex digits, no "#"
    body_size: int
    blocks: tuple[Block, ...]

    @property
    def tables(self) -> list[Block]:
        return [b for b in self.blocks if b.kind == "table"]


# ---------- checking a spec ----------


def _text(value, where: str, limit: int = MAX_TEXT, required: bool = True) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"{where} is empty.")
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError(f"{where} must be text.")
    return str(value).strip()[:limit]


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError("A table cell must be text or a number, not true or false.")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (int, float, str)):
        return str(value).strip()[:MAX_TEXT]
    raise ValueError("A table cell must be text or a number.")


def _block(raw, index: int, row_budget: list[int]) -> Block:
    where = f"Block {index + 1}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object with a 'type'.")
    kind = raw.get("type")
    if kind not in BLOCK_TYPES:
        raise ValueError(f"{where} has type {kind!r}; it must be one of {', '.join(BLOCK_TYPES)}.")
    if kind == "heading":
        level = raw.get("level", 1)
        if not isinstance(level, int) or isinstance(level, bool) or not 1 <= level <= 3:
            raise ValueError(f"{where}: a heading level is 1, 2 or 3.")
        return Block("heading", text=_text(raw.get("text"), f"{where} heading text"), level=level)
    if kind == "paragraph":
        return Block("paragraph", text=_text(raw.get("text"), f"{where} text"))
    if kind in ("bullets", "numbered"):
        items = raw.get("items")
        if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
            raise ValueError(f"{where}: give 1 to {MAX_ITEMS} items in 'items'.")
        return Block(kind, items=tuple(_text(i, f"{where} item") for i in items))
    if kind == "page_break":
        return Block("page_break")
    # table
    headers = raw.get("headers")
    if not isinstance(headers, list) or not headers or len(headers) > MAX_COLUMNS:
        raise ValueError(f"{where}: give 1 to {MAX_COLUMNS} column names in 'headers'.")
    headers = tuple(_text(h, f"{where} header") for h in headers)
    rows = raw.get("rows", [])
    if not isinstance(rows, list):
        raise ValueError(f"{where}: 'rows' must be a list of rows.")
    row_budget[0] -= len(rows)
    if row_budget[0] < 0:
        raise ValueError(f"The tables hold more than {MAX_ROWS} rows in all. Split the file or summarise.")
    checked = []
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, list) or len(row) != len(headers):
            raise ValueError(f"{where}, row {number}: each row needs exactly {len(headers)} cells.")
        checked.append(tuple(_cell(c) for c in row))
    return Block("table", headers=headers, rows=tuple(checked), caption=_text(raw.get("caption"), where, required=False))


def _same_words(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold().strip(" .:") == " ".join(b.split()).casefold().strip(" .:")


def parse_style(style) -> tuple[str, str]:
    """(font, accent as six hex digits); anything unknown becomes the default."""
    style = style if isinstance(style, dict) else {}
    font = style.get("font") if style.get("font") in FONTS else DEFAULT_FONT
    match = _ACCENT.match(str(style.get("accent") or ""))
    return font, match.group(1).upper() if match else DEFAULT_ACCENT


_LIST_LINE = re.compile(r"^\s*[-*•]\s+(.*)$")


def _fields_swapped(raw):
    """Models mix up "text" and "items": a heading or paragraph given as items, a list given as text."""
    if not isinstance(raw, dict):
        return raw
    kind, text, items = raw.get("type"), raw.get("text"), raw.get("items")
    empty_text = not (isinstance(text, str) and text.strip()) and not isinstance(text, (int, float))
    if kind in ("heading", "paragraph") and empty_text and isinstance(items, list) and items:
        words = [str(i).strip() for i in items if isinstance(i, (str, int, float)) and str(i).strip()]
        if words:
            return {**raw, "text": (" " if kind == "heading" else chr(10)).join(words)}
    if kind in ("bullets", "numbered") and not items and isinstance(text, str) and text.strip():
        lines = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip() for line in text.split(chr(10))]
        return {**raw, "items": [line for line in lines if line]}
    return raw


def _unpacked(raw) -> list:
    """A small model may put a whole list into one paragraph ("Plan, then - a, - b" on their own lines):
    it is split into the blocks it stands for."""
    if not isinstance(raw, dict) or raw.get("type") != "paragraph" or not isinstance(raw.get("text"), str):
        return [raw]
    lines = raw["text"].split(chr(10))
    if not any(_LIST_LINE.match(line) for line in lines):
        return [raw]
    pieces: list = []
    for line in lines:
        item = _LIST_LINE.match(line)
        if item and item.group(1).strip():
            if not pieces or pieces[-1]["type"] != "bullets":
                pieces.append({"type": "bullets", "items": []})
            pieces[-1]["items"].append(item.group(1).strip())
        elif line.strip():
            pieces.append({"type": "paragraph", "text": line.strip()})
    return pieces or [raw]


def parse_spec(args: dict) -> DocSpec:
    """The spec the model wrote, checked. Unknown fonts and colours fall back to the defaults."""
    fmt = args.get("format")
    if fmt not in DOC_FORMATS:
        raise ValueError(f"'format' must be one of {', '.join(DOC_FORMATS)}.")
    title = _text(args.get("title"), "'title'", limit=MAX_TITLE)
    raw_blocks = args.get("blocks")
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise ValueError("'blocks' must be a non-empty list, in the order they appear in the file.")
    if len(raw_blocks) > MAX_BLOCKS:
        raise ValueError(f"At most {MAX_BLOCKS} blocks; this has {len(raw_blocks)}. Shorten it.")
    row_budget = [MAX_ROWS]
    raw_blocks = [piece for raw in raw_blocks for piece in _unpacked(_fields_swapped(raw))]
    blocks = tuple(_block(raw, i, row_budget) for i, raw in enumerate(raw_blocks))
    if fmt in ("xlsx", "csv") and not any(b.kind == "table" for b in blocks):
        raise ValueError("An xlsx or csv file holds tables. Add a 'table' block, or make a docx or pdf instead.")

    style = args.get("style") or {}
    if not isinstance(style, dict):
        raise ValueError("'style' must be an object.")
    font, accent = parse_style(style)
    size = style.get("body_size", 11)
    body_size = size if isinstance(size, int) and not isinstance(size, bool) and size in BODY_SIZES else 11
    # the title is already the file's heading: a first heading that repeats it would show it twice
    if blocks and blocks[0].kind in ("heading", "paragraph") and _same_words(blocks[0].text, title):
        blocks = blocks[1:]
    return DocSpec(title=title, fmt=fmt, font=font, accent=accent, body_size=body_size, blocks=blocks)


# ---------- writing ----------


def render(spec: DocSpec, out_dir: Path, stem: str, runner: Callable[[list[str]], int] = _default_runner) -> Path:
    """Writes the file into out_dir and returns its path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if spec.fmt in ("xlsx", "csv"):
        tables = [
            Table(headers=list(b.headers), rows=[list(r) for r in b.rows], title=b.caption, sheet=b.caption or "Sheet")
            for b in spec.tables
        ]
        if spec.fmt == "csv":
            return write_csv(tables, out_dir / f"{stem}.csv")
        path = write_xlsx(tables, out_dir / f"{stem}.xlsx")
        _accent_xlsx_headers(path, spec.accent)
        return path
    if spec.fmt == "docx":
        return _write_docx(spec, out_dir / f"{stem}.docx")
    source = out_dir / f"{stem}.md"
    source.write_text(_markdown(spec), encoding="utf-8")
    return export_markdown(source, out_dir, fmt="pdf", runner=runner)


def _accent_xlsx_headers(path: Path, accent: str) -> None:
    """The header row of every sheet takes the chosen colour, with white bold text."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill

    workbook = load_workbook(path)
    for sheet in workbook.worksheets:
        for cell in sheet[1]:
            cell.fill = PatternFill("solid", start_color=accent, end_color=accent)
            cell.font = Font(bold=True, color="FFFFFF")
    workbook.save(path)


def _markdown(spec: DocSpec) -> str:
    """The PDF route: pandoc reads Markdown, and the Docent PDF template supplies the look."""
    parts = [f"# {spec.title}"]
    for block in spec.blocks:
        if block.kind == "heading":
            parts.append(f"{'#' * (block.level + 1)} {block.text}")
        elif block.kind == "paragraph":
            parts.append(block.text)
        elif block.kind == "bullets":
            parts.append("\n".join(f"- {item}" for item in block.items))
        elif block.kind == "numbered":
            parts.append("\n".join(f"{n}. {item}" for n, item in enumerate(block.items, start=1)))
        elif block.kind == "table":
            if block.caption:
                parts.append(f"**{block.caption}**")
            parts.append(_pipe_table(block))
    return "\n\n".join(parts) + "\n"


def _pipe_table(block: Block) -> str:
    def cell(text: str) -> str:
        return text.replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(cell(h) for h in block.headers) + " |"]
    lines.append("|" + "|".join("---" for _ in block.headers) + "|")
    lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in block.rows]
    return "\n".join(lines)


def _shade(cell, hex_fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), hex_fill)
    cell._tc.get_or_add_tcPr().append(shading)


def _write_docx(spec: DocSpec, path: Path) -> Path:
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor

    accent = RGBColor.from_string(spec.accent)
    document = Document()
    for name in ("Normal", "List Bullet", "List Number"):
        document.styles[name].font.name = spec.font
    document.styles["Normal"].font.size = Pt(spec.body_size)
    for name in ("Title", "Heading 1", "Heading 2", "Heading 3"):
        style = document.styles[name]
        style.font.name = spec.font
        style.font.color.rgb = accent
    for section in document.sections:
        section.left_margin = section.right_margin = Inches(1)
        section.top_margin = section.bottom_margin = Inches(1)

    document.add_heading(spec.title, level=0)
    for block in spec.blocks:
        if block.kind == "heading":
            document.add_heading(block.text, level=block.level)
        elif block.kind == "paragraph":
            document.add_paragraph(block.text)
        elif block.kind == "bullets":
            for item in block.items:
                document.add_paragraph(item, style="List Bullet")
        elif block.kind == "numbered":
            for item in block.items:
                document.add_paragraph(item, style="List Number")
        elif block.kind == "page_break":
            document.add_page_break()
        elif block.kind == "table":
            if block.caption:
                caption = document.add_paragraph().add_run(block.caption)
                caption.bold = True
            table = document.add_table(rows=1 + len(block.rows), cols=len(block.headers))
            table.style = document.styles["Table Grid"]
            for c, header in enumerate(block.headers):
                cell = table.rows[0].cells[c]
                cell.text = ""
                run = cell.paragraphs[0].add_run(header)
                run.bold = True
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                _shade(cell, spec.accent)
            for r, row in enumerate(block.rows, start=1):
                for c, value in enumerate(row):
                    table.rows[r].cells[c].text = value
    document.save(path)
    return path


def document_markdown(spec: DocSpec) -> str:
    """The spec as Markdown, to change the document later."""
    return _markdown(spec)


def describe(spec: DocSpec) -> str:
    """What the reply says about the file: the choices made for it, in a few words."""
    if spec.fmt == "pdf":
        look = "the Docent PDF look"
    elif spec.fmt == "csv":
        look = "plain comma-separated values"
    elif spec.fmt == "xlsx":
        look = f"a shaded header in #{spec.accent}"
    else:
        look = f"{spec.font} {spec.body_size} pt, headings in #{spec.accent}"
    tables = len(spec.tables)
    return f"Written with {look}; {tables} table{'s' if tables != 1 else ''}."
