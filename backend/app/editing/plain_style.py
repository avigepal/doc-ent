"""Plainly worded styling ("make the salary line bold", "header row bold with a yellow fill"), read from
the words and applied by code. Nothing but what was asked is changed.

parse_style() answers only when it understands the whole request; anything else returns None and goes to
the model-driven editors.
"""

from __future__ import annotations

import re
from copy import copy
from dataclasses import dataclass
from pathlib import Path

COLORS = {
    "dark red": "8B0000", "dark blue": "1F3864", "dark green": "1E5B3A", "light blue": "ADD8E6",
    "light green": "C6EFCE", "light grey": "D9D9D9", "light gray": "D9D9D9", "dark grey": "595959",
    "dark gray": "595959", "red": "C00000", "blue": "0000FF", "green": "008000", "yellow": "FFFF00",
    "orange": "FFA500", "black": "000000", "white": "FFFFFF", "grey": "808080", "gray": "808080",
    "pink": "FFC0CB", "brown": "8B4513", "navy": "1F3864",
}
FONTS = ("Times New Roman", "Calibri", "Arial", "Georgia", "Cambria", "Verdana", "Courier New", "Tahoma")
_COLOR = "|".join(sorted(COLORS, key=len, reverse=True))

# words that say nothing about what to change; anything else left over means the request holds more
_FILLER = frozenset(
    "a an the please make change set turn format use apply give put show to in with of and it its be as "
    "font text colour color style styling size pt points point should all whole entire document file sheet "
    "spreadsheet excel word add".split()
)


@dataclass(frozen=True)
class StyleAsk:
    target: str  # "all" | "headings" | "title" | "header" | "column" | "match"
    value: str = ""  # the column's name or letter, or the word that picks a line or row
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: str = ""
    fill: str = ""
    font: str = ""
    size: int = 0

    def described(self) -> str:
        parts = [name for name, on in (("bold", self.bold), ("italic", self.italic), ("underlined", self.underline)) if on]
        if self.color:
            parts.append(f"text colour #{self.color}")
        if self.fill:
            parts.append(f"fill #{self.fill}")
        if self.font:
            parts.append(self.font)
        if self.size:
            parts.append(f"{self.size} pt")
        where = {
            "all": "all the text",
            "headings": "the headings",
            "title": "the title",
            "header": "the header row",
            "column": f"column {self.value}",
            "match": f"the lines or rows with “{self.value}”",
        }[self.target]
        return f"{', '.join(parts)} on {where}"


def parse_style(instruction: str) -> StyleAsk | None:
    rest = " " + " ".join(instruction.strip().rstrip(".!").split()) + " "
    found: dict = {}

    def take(pattern: str) -> re.Match | None:
        nonlocal rest
        match = re.search(pattern, rest, re.IGNORECASE)
        if match:
            rest = rest[: match.start()] + " " + rest[match.end() :]
        return match

    # fills first: their colour is not the text colour
    fill = take(rf"\b({_COLOR})\s+(?:fill|background|highlight(?:ing)?|shading)\b") or take(
        rf"\b(?:fill|background|highlight|shade)(?:\s+(?:it|them))?(?:\s+(?:in|with|of))?(?:\s+an?)?\s+({_COLOR})\b"
    )
    if fill:
        found["fill"] = COLORS[fill.group(1).lower()]
    elif re.search(r"\bhighlight\b", rest, re.IGNORECASE):
        color = take(rf"\b({_COLOR})\b")
        take(r"\bhighlight(?:ed)?\b")
        found["fill"] = COLORS[color.group(1).lower()] if color else COLORS["yellow"]

    for name in FONTS:
        if take(rf"\b{name}\b"):
            found["font"] = name
            break
    size = take(r"\b(?:font\s+)?size\s*(?:to\s+|of\s+)?(\d{1,2})(?:\s*(?:pt|points?))?\b") or take(r"\b(\d{1,2})\s*(?:pt|points?)\b")
    if size:
        if not 6 <= int(size.group(1)) <= 72:
            return None
        found["size"] = int(size.group(1))

    # the target
    column = take(r"\bcolumn\s+([A-Z])\b(?!\w)") or take(r"\b(\w+)\s+column\b")
    if take(r"\bheader\s+row\b") or take(r"\bheaders\b") or take(r"\bheader\b"):
        found["target"] = "header"
    elif column:
        found["target"], found["value"] = "column", column.group(1)
    elif take(r"\bheadings?\b"):
        found["target"] = "headings"
    elif take(r"\btitle\b"):
        found["target"] = "title"
    else:
        line = take(r"\b(?:line|row|paragraph|sentence)\s+(?:with|about|containing|for|mentioning)\s+(?:the\s+)?[\"“']?(\w[\w-]*)[\"”']?") or take(
            r"\b([\w-]+)\s+(?:line|row|paragraph|sentence)\b"
        )
        if line and line.group(1).lower() not in _FILLER:
            found["target"], found["value"] = "match", line.group(1)
        elif line:
            return None
        elif take(r"\b(?:whole|entire|all)\b(?:\s+(?:the\s+)?(?:document|file|sheet|spreadsheet|text))?") or take(r"\bdocument\b"):
            found["target"] = "all"

    for key, pattern in (("bold", r"\bbold(?:ed)?\b"), ("italic", r"\bitalic(?:s|i[sz]ed)?\b"), ("underline", r"\bunderlined?\b")):
        if take(pattern):
            found[key] = True
    color = take(rf"\b({_COLOR})\b")
    if color:
        found["color"] = COLORS[color.group(1).lower()]

    props = set(found) - {"target", "value"}
    if not props:
        return None
    if "target" not in found:
        if props - {"font", "size"}:
            return None  # bold or a colour needs to be told where
        found["target"] = "all"
    if any(word.lower() not in _FILLER for word in re.findall(r"[\w'-]+", rest)):
        return None
    return StyleAsk(**found)


# ---------- Word ----------


def _all_paragraphs(document):
    yield from document.paragraphs
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from cell.paragraphs


def _word_targets(document, ask: StyleAsk) -> list:
    paragraphs = [p for p in _all_paragraphs(document) if p.text.strip()]
    if ask.target == "all":
        return paragraphs
    if ask.target == "headings":
        return [p for p in paragraphs if p.style.name.startswith(("Heading", "Title"))]
    if ask.target == "title":
        titles = [p for p in paragraphs if p.style.name == "Title"]
        return titles or [p for p in paragraphs if p.style.name.startswith("Heading")][:1]
    if ask.target == "match":
        word = re.compile(rf"(?<!\w){re.escape(ask.value)}(?!\w)", re.IGNORECASE)
        return [p for p in paragraphs if word.search(p.text)]
    return []


def style_docx(source: Path, destination: Path, ask: StyleAsk) -> int:
    """Applies the style to the runs of the paragraphs meant; returns how many there were (0: nothing saved)."""
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    document = Document(source)
    targets = _word_targets(document, ask)
    for paragraph in targets:
        for run in paragraph.runs:
            if ask.bold:
                run.bold = True
            if ask.italic:
                run.italic = True
            if ask.underline:
                run.underline = True
            if ask.color:
                run.font.color.rgb = RGBColor.from_string(ask.color)
            if ask.size:
                run.font.size = Pt(ask.size)
            if ask.font:
                run.font.name = ask.font
                run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), ask.font)
        if ask.fill:
            for run in paragraph.runs:
                shading = OxmlElement("w:shd")
                shading.set(qn("w:val"), "clear")
                shading.set(qn("w:color"), "auto")
                shading.set(qn("w:fill"), ask.fill)
                run._element.get_or_add_rPr().append(shading)
    if targets:
        document.save(destination)
    return len(targets)


# ---------- Excel ----------


def _sheet_cells(ws, ask: StyleAsk) -> list:
    rows = [list(r) for r in ws.iter_rows() if any(c.value is not None for c in r)]
    if not rows:
        return []
    if ask.target == "all":
        return [c for r in rows for c in r if c.value is not None]
    if ask.target in ("header", "headings", "title"):
        return [c for c in rows[0] if c.value is not None]
    if ask.target == "column":
        wanted = ask.value.casefold()
        index = next((i for i, c in enumerate(rows[0]) if str(c.value or "").strip().casefold() == wanted), None)
        if index is None and len(ask.value) == 1:
            index = next((i for i, c in enumerate(rows[0]) if c.column_letter == ask.value.upper()), None)
        return [] if index is None else [r[index] for r in rows]
    word = re.compile(rf"(?<!\w){re.escape(ask.value)}(?!\w)", re.IGNORECASE)
    return [c for r in rows if any(word.search(str(x.value or "")) for x in r) for c in r if c.value is not None]


def style_xlsx(source: Path, destination: Path, ask: StyleAsk) -> int:
    """Applies the style to the cells meant; returns how many there were (0: nothing saved)."""
    from openpyxl import load_workbook
    from openpyxl.styles import PatternFill

    workbook = load_workbook(source)
    count = 0
    for ws in workbook.worksheets:
        for cell in _sheet_cells(ws, ask):
            font = copy(cell.font)
            changes = {}
            if ask.bold:
                changes["b"] = True
            if ask.italic:
                changes["i"] = True
            if ask.underline:
                changes["u"] = "single"
            if ask.color:
                changes["color"] = ask.color
            if ask.size:
                changes["sz"] = ask.size
            if ask.font:
                changes["name"] = ask.font
                changes["scheme"] = None
            if changes:
                from openpyxl.styles import Font

                values = {k: getattr(font, k) for k in ("name", "sz", "b", "i", "u", "color", "strike", "vertAlign", "scheme", "family")}
                values.update(changes)
                cell.font = Font(**values)
            if ask.fill:
                cell.fill = PatternFill("solid", start_color=ask.fill, end_color=ask.fill)
            count += 1
    if count:
        workbook.save(destination)
    return count
