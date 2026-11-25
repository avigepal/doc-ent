"""Checks made by code, not by the model, before a file is shown.

A value extracted from a document must be in that document, however it is written there: 120000 for
"1,20,000", 2024-05-03 for "3 May 2024". Text may be reworded, so it is compared by its words.
A finished file is reopened and compared with what was meant to be in it.
"""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

from openpyxl import load_workbook

from app.agent.types import AgentColumn
from app.export.tables import Table, as_cell_value, csv_safe

MIN_WORD_OVERLAP = 0.5


# ---------- numbers ----------

_SCALES = {
    "thousand": 1e3, "k": 1e3, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "million": 1e6, "mn": 1e6, "m": 1e6,
    "crore": 1e7, "crores": 1e7, "cr": 1e7, "billion": 1e9, "bn": 1e9, "b": 1e9, "trillion": 1e12,
}  # fmt: skip
_NUMBER_TOKEN = re.compile(
    r"(?P<open>\()?\s*(?P<sign>[-−–])?\s*(?:[$€£₹¥]|rs\.?|usd|inr|eur)?\s*(?P<sign2>[-−])?"
    r"(?P<digits>\d{1,3}(?:[  ]\d{3})+(?:[.,]\d+)?(?!\d)|\d[\d.,']*)"
    r"\s*(?P<percent>%)?"
    rf"(?:\s*(?P<scale>{'|'.join(sorted(_SCALES, key=len, reverse=True))})\b)?",
    re.IGNORECASE,
)
_NUMBER_WORDS = {
    w: float(i)
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen twenty".split()
    )
}
_NUMERIC_VALUE = re.compile(
    r"^\(?\s*[-−+]?\s*(?:[$€£₹¥]|rs\.?|usd|inr|eur)?\s*[-−]?\d[\d.,'  ]*\s*%?\s*\)?$", re.IGNORECASE
)


def _digit_readings(digits: str) -> set[float]:
    """Every number these digits can stand for: "1.200" is 1.2 and 1200; "1,20,000" only 120000."""
    text = re.sub(r"[  ']", "", digits).rstrip(".,")
    if not text:
        return set()
    commas, dots = text.count(","), text.count(".")
    candidates: set[str] = set()
    if commas and dots:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        candidates.add(text.replace(thousands, "").replace(decimal, "."))
    elif commas:
        groups = text.split(",")
        if len(groups[-1]) == 3 and all(len(g) in (2, 3) for g in groups[1:]):
            candidates.add(text.replace(",", ""))
        elif commas == 1:
            candidates.add(text.replace(",", "."))
    elif dots == 1:
        candidates.add(text)
        if len(text.split(".")[1]) == 3 and not text.startswith("0"):
            candidates.add(text.replace(".", ""))
    elif dots:
        if all(len(g) == 3 for g in text.split(".")[1:]):
            candidates.add(text.replace(".", ""))
    else:
        candidates.add(text)
    readings = set()
    for candidate in candidates:
        try:
            readings.add(float(candidate))
        except ValueError:
            continue
    return readings


def _number_readings(text: str) -> set[float]:
    found: set[float] = set()
    for match in _NUMBER_TOKEN.finditer(" ".join(text.split())):  # (also keeps the pattern's spaces short)
        # "3 200" is 3200, or two numbers beside each other
        readings = _digit_readings(match["digits"]).union(*(_digit_readings(g) for g in match["digits"].split()))
        for number in readings:
            values = {number}
            if match["percent"]:
                values.add(number / 100)
            if match["scale"]:
                values.add(number * _SCALES[match["scale"].lower()])
            found |= values
            if match["open"] or match["sign"] or match["sign2"]:
                found |= {-v for v in values}
    return found


@lru_cache(maxsize=256)
def _source_numbers(source: str) -> frozenset[float]:
    words = {_NUMBER_WORDS[w] for w in re.findall(r"[a-z]+", source.lower()) if w in _NUMBER_WORDS}
    return frozenset(_number_readings(source) | words)


def _number_found(value: str, source: str) -> bool:
    text = value.strip()
    negative = bool(re.match(r"^\(|^\W*[-−]", text))
    readings = {r for r in _number_readings(text) if not negative or r < 0} or _number_readings(text)
    return any(math.isclose(r, s, rel_tol=1e-9, abs_tol=1e-9) for r in readings for s in _source_numbers(source))


# ---------- dates ----------

_MONTHS = {
    name: i
    for i, names in enumerate(
        ("jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july", "aug august",
         "sep sept september", "oct october", "nov november", "dec december"), start=1
    )
    for name in names.split()
}  # fmt: skip
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ISO = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})(?!\d)")
_DAY_MONTH = re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s.-]*(?:of\s+)?({_MONTH})\b[\s.,-]*(\d{{4}}|\d{{2}})(?!\d)", re.I)
_MONTH_DAY = re.compile(rf"\b({_MONTH})\b[\s.]*(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)", re.I)
_MONTH_YEAR = re.compile(rf"\b({_MONTH})\b[\s.,'-]*(\d{{4}})(?!\d)", re.I)
_YEAR_MONTH = re.compile(r"(?<!\d)(\d{4})-(\d{2})(?![\d-])")
_YEAR = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def _year(text: str) -> int:
    number = int(text)
    return number if len(text) == 4 else (2000 + number if number < 70 else 1900 + number)


def _iso(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


@lru_cache(maxsize=256)
def _dates(text: str) -> frozenset[str]:
    """Every date in the text: full ("2024-05-03", both orders of 03/05/2024), month ("2024-05"), year."""
    full: set[str | None] = set()
    for y, m, d in _ISO.findall(text):
        full.add(_iso(int(y), int(m), int(d)))
    for a, b, y in _NUMERIC_DATE.findall(text):
        full |= {_iso(_year(y), int(b), int(a)), _iso(_year(y), int(a), int(b))}
    for d, name, y in _DAY_MONTH.findall(text):
        full.add(_iso(_year(y), _MONTHS[name.lower()], int(d)))
    for name, d, y in _MONTH_DAY.findall(text):
        full.add(_iso(int(y), _MONTHS[name.lower()], int(d)))
    dates = {d for d in full if d}
    months = {d[:7] for d in dates} | {f"{y}-{m}" for y, m in _YEAR_MONTH.findall(text)}
    months |= {f"{y}-{_MONTHS[name.lower()]:02d}" for name, y in _MONTH_YEAR.findall(text)}
    years = {m[:4] for m in months} | set(_YEAR.findall(text))
    return frozenset(dates | months | years)


def _date_found(value: str, source: str) -> bool:
    text = value.strip()[:40]
    in_source = _dates(source)
    if re.fullmatch(r"\d{4}(?:-\d{2}){0,2}", text):
        return text in in_source
    precise = [d for d in _dates(text) if len(d) == 10] or [d for d in _dates(text) if len(d) == 7]
    if precise:
        return any(d in in_source for d in precise)
    return text.casefold() in source.casefold()


# ---------- ids, addresses, phones, text ----------


def _id_found(value: str, source: str) -> bool:
    runs = re.findall(r"[^\W\d_]+|\d+", value.casefold())
    if not runs:
        return value.strip() in source
    pattern = r"[\s\-_/.#:]*".join(re.escape(run) for run in runs)
    return bool(re.search(rf"(?<!\w){pattern}(?!\w)", source.casefold()))


def _email_found(value: str, source: str) -> bool:
    return bool(re.search(rf"(?<![\w.+-]){re.escape(value.strip().casefold())}(?![\w-])", source.casefold()))


_PHONE = re.compile(r"\+?\(?\+?\d[\d\s().\- /]{5,}\d")


def _phone_digits(text: str) -> str:
    return re.sub(r"\D", "", text)[-10:]


def _phone_found(value: str, source: str) -> bool:
    wanted = _phone_digits(value)
    return bool(wanted) and any(
        _phone_digits(m.group()) == wanted for m in _PHONE.finditer(source)
    )


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


@lru_cache(maxsize=256)
def _source_words(source: str) -> frozenset[str]:
    return frozenset(_words(source))


def word_overlap(value: str, source: str) -> float:
    """The share of the value's words that are in the source."""
    words = _words(value)
    if not words:
        return 1.0
    known = _source_words(source)
    return sum(1 for w in words if w in known) / len(words)


_FINDERS = {"number": _number_found, "date": _date_found, "id": _id_found, "email": _email_found, "phone": _phone_found}


def value_in_source(value: str, kind: str, source: str) -> bool:
    finder = _FINDERS.get(kind)
    if finder is None:
        return word_overlap(value, source) >= MIN_WORD_OVERLAP
    return finder(value, source)


_EMAIL_VALUE = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
_DATE_VALUE = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?(?:[T ].*)?$")


def infer_kind(value: str, kind: str) -> str:
    """How this value is checked: the column's kind, unless the value is plainly something else
    ("5 years" in a number column is text; an email address in a text column is an email)."""
    text = value.strip()
    digits = sum(c.isdigit() for c in text)
    if kind == "calculated":
        return kind
    if _EMAIL_VALUE.match(text):
        return "email"
    if kind == "phone":
        return "phone" if digits >= 7 else "text"
    if kind == "id":
        return "id" if digits else "text"
    if _DATE_VALUE.match(text) or (kind == "date" and digits):
        return "date"
    if _NUMERIC_VALUE.match(text):
        return "number"
    if kind == "text" and digits >= 2 and len(text) >= 4 and re.fullmatch(r"[\w./#-]+", text) and re.search(r"[^\W\d_]", text):
        return "id"
    return "text"


# ---------- rows ----------


@dataclass(frozen=True)
class CellIssue:
    row: int
    column: str
    value: str
    exact: bool  # a number, date, id, email or phone that is not in the source; otherwise text that mostly isn't


def find_issues(rows: list[dict], columns: list[AgentColumn], sources: list[str]) -> list[CellIssue]:
    """Values that are not in the text their row came from (one source text per row)."""
    issues = []
    for index, (row, source) in enumerate(zip(rows, sources)):
        for column in columns:
            value = str(row.get(column.name) or "").strip()
            if not value or column.kind == "calculated" or value.casefold() in ("yes", "no"):
                continue
            kind = infer_kind(value, column.kind)
            if not value_in_source(value, kind, source):
                issues.append(CellIssue(index, column.name, value, kind != "text"))
    return issues


# ---------- files ----------


def _same_cell(expected, found) -> bool:
    if expected in ("", None):
        return found in ("", None)
    return expected == found


def check_workbook(path: Path, tables: list[Table]) -> list[str]:
    """What is wrong with a written .xlsx, compared with the tables it should hold; [] when nothing is."""
    try:
        workbook = load_workbook(path)
    except Exception as exc:
        return [f"the file can't be opened ({exc})"]
    sheets = workbook.worksheets
    if len(sheets) != len(tables):
        return [f"it has {len(sheets)} sheets instead of {len(tables)}"]
    problems = []
    for sheet, table in zip(sheets, tables):
        expected = [list(table.headers)] + [[as_cell_value(c) for c in row] for row in table.rows]
        if sheet.max_row != len(expected):
            problems.append(f"sheet {sheet.title}: {sheet.max_row} rows instead of {len(expected)}")
            continue
        for r, values in enumerate(expected, start=1):
            for c, value in enumerate(values, start=1):
                cell = sheet.cell(row=r, column=c)
                if not _same_cell(value, cell.value):
                    problems.append(f"sheet {sheet.title}: cell {cell.coordinate} differs")
    return problems


def _csv_rows(path: Path) -> list[list[list[str]]]:
    def parse(data: bytes) -> list[list[str]]:
        return list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))

    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as bundle:
            return [parse(bundle.read(name)) for name in bundle.namelist()]
    return [parse(path.read_bytes())]


def check_csv(path: Path, tables: list[Table]) -> list[str]:
    """The same for a .csv (or a .zip of several)."""
    try:
        files = _csv_rows(path)
    except Exception as exc:
        return [f"the file can't be opened ({exc})"]
    if len(files) != len(tables):
        return [f"it has {len(files)} tables instead of {len(tables)}"]
    problems = []
    for rows, table in zip(files, tables):
        expected = [[csv_safe(c) for c in row] for row in [table.headers, *table.rows]]
        for number, row in enumerate(rows, start=1):
            if len(row) != len(table.headers):
                problems.append(f"row {number} has {len(row)} values instead of {len(table.headers)}")
        if not problems and rows != expected:
            problems.append("its cells differ from the table")
    return problems
