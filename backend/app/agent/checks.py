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
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from openpyxl import load_workbook

from app.agent.types import AgentColumn
from app.export.tables import Table, csv_safe

MIN_WORD_OVERLAP = 0.5


# ---------- numbers ----------

_SCALES = {
    "thousand": 10**3, "k": 10**3, "lakh": 10**5, "lakhs": 10**5, "lac": 10**5, "lacs": 10**5, "million": 10**6,
    "mn": 10**6, "m": 10**6, "crore": 10**7, "crores": 10**7, "cr": 10**7, "billion": 10**9, "bn": 10**9, "b": 10**9,
    "trillion": 10**12,
}  # fmt: skip
# one letter can also be a unit ("5 m" is five metres): then both readings are possible
_AMBIGUOUS_SCALES = ("k", "m", "b")
_NUMBER_TOKEN = re.compile(
    r"(?P<open>\()?\s*(?P<sign>[-−–])?\s*(?:[$€£₹¥]|rs\.?|usd|inr|eur)?\s*(?P<sign2>[-−])?"
    r"(?P<digits>\d{1,3}(?:[  ]\d{3})+(?:[.,]\d+)?(?!\d)|\d[\d.,']*)"
    r"\s*(?P<percent>%)?"
    rf"(?:\s*(?P<scale>{'|'.join(sorted(_SCALES, key=len, reverse=True))})\b)?",
    re.IGNORECASE,
)
_UNITS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen"
).split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth".split()
_NUMBER_WORDS = {w: Decimal(i) for i, w in enumerate(_UNITS)}
_NUMBER_WORDS.update({w: Decimal(20 + 10 * i) for i, w in enumerate(_TENS)})
_NUMBER_WORDS.update({w: Decimal(i) for i, w in enumerate(_ORDINALS, start=1)})
_NUMBER_WORDS["hundred"] = Decimal(100)
_COMPOUND = re.compile(rf"\b({'|'.join(_TENS)})[\s-]+({'|'.join(_UNITS[1:10])})\b")
_NUMERIC_VALUE = re.compile(
    r"^\(?\s*[-−+]?\s*(?:[$€£₹¥]|rs\.?|usd|inr|eur)?\s*[-−]?\d[\d.,'  ]*\s*%?\s*\)?$", re.IGNORECASE
)


def _digit_readings(digits: str) -> set[Decimal]:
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
            readings.add(Decimal(candidate))
        except InvalidOperation:
            continue
    return readings


def _scaled(match: re.Match, numbers: set[Decimal], keep_plain: bool) -> set[Decimal]:
    """With its percent sign and its "million" applied. `keep_plain`: the bare number counts as well."""
    values = set(numbers)
    if match["scale"]:
        scale = match["scale"].lower()
        scaled = {n * _SCALES[scale] for n in numbers}
        values = values | scaled if keep_plain or scale in _AMBIGUOUS_SCALES else scaled
    if match["percent"]:
        values = values | {n / 100 for n in numbers}
    return values


def _one_line(text: str) -> str:
    return " ".join(text.split())  # (also keeps the pattern's runs of spaces short)


@lru_cache(maxsize=256)
def _source_numbers(source: str) -> frozenset[Decimal]:
    found: set[Decimal] = set()
    for match in _NUMBER_TOKEN.finditer(_one_line(source)):
        # "3 200" is 3200, or two numbers beside each other
        numbers = _digit_readings(match["digits"]).union(*(_digit_readings(g) for g in match["digits"].split()))
        values = _scaled(match, numbers, keep_plain=True)
        found |= values
        if match["open"] or match["sign"] or match["sign2"]:
            found |= {-v for v in values}
    lower = source.lower()
    found |= {_NUMBER_WORDS[w] for w in re.findall(r"[a-z]+", lower) if w in _NUMBER_WORDS}
    found |= {_NUMBER_WORDS[tens] + _NUMBER_WORDS[unit] for tens, unit in _COMPOUND.findall(lower)}
    return frozenset(found)


def _token_readings(match: re.Match, digits: str) -> set[Decimal]:
    """What one number in a value stands for, with its sign."""
    values = _scaled(match, _digit_readings(digits), keep_plain=False)
    if match["open"] or match["sign2"] or (match["sign"] and match.start() == 0):
        return {-v for v in values}
    if match["sign"]:  # a dash inside the value: a range ("5-10") or a minus
        return values | {-v for v in values}
    return values


def _numbers_found(value: str, source: str) -> bool:
    """Every number in the value is in the source."""
    known = _source_numbers(source)
    for match in _NUMBER_TOKEN.finditer(_one_line(value)):
        groups = match["digits"].split()
        whole = bool(_token_readings(match, match["digits"]) & known)
        apart = len(groups) > 1 and all(_digit_readings(g) & known for g in groups)
        if not whole and not apart:
            return False
    return True


def single_number(text: str) -> Decimal | None:
    """The number a cell holds ("Rs. 1200", "(500)", "2 lakh"); None when there is none, several, or more
    than one way to read it."""
    matches = list(_NUMBER_TOKEN.finditer(_one_line(text or "")))
    if len(matches) != 1:
        return None
    readings = _token_readings(matches[0], matches[0]["digits"])
    return next(iter(readings)) if len(readings) == 1 else None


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
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2}) ?[-/.] ?(\d{1,2}) ?[-/.] ?(\d{4}|\d{2})(?!\d)")
_DAY_MONTH = re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s.-]*(?:of\s+)?({_MONTH})\b[\s.,'’-]*(\d{{4}}|\d{{2}})(?!\d)", re.I)
_MONTH_DAY = re.compile(rf"\b({_MONTH})\b[\s.]*(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)", re.I)
_MONTH_YEAR = re.compile(rf"\b({_MONTH})\b[\s.,'’-]*(\d{{4}})(?!\d)", re.I)
_YEAR_MONTH = re.compile(r"(?<!\d)(\d{4})-(0[1-9]|1[0-2])(?![\d-])")


def _year(text: str) -> int:
    number = int(text)
    return number if len(text) == 4 else (2000 + number if number < 70 else 1900 + number)


def _iso(year: int, month: int, day: int) -> set[str]:
    try:
        return {date(year, month, day).isoformat()}
    except ValueError:
        return set()


def _both_orders(a: str, b: str, y: str) -> set[str]:
    return _iso(_year(y), int(b), int(a)) | _iso(_year(y), int(a), int(b))


# (pattern, what a match can mean): full dates first, so a month or a year inside one is not read again
_DATE_READERS = (
    (_ISO, lambda y, m, d: _iso(int(y), int(m), int(d))),
    (_NUMERIC_DATE, _both_orders),
    (_DAY_MONTH, lambda d, name, y: _iso(_year(y), _MONTHS[name.lower()], int(d))),
    (_MONTH_DAY, lambda name, d, y: _iso(int(y), _MONTHS[name.lower()], int(d))),
    (_MONTH_YEAR, lambda name, y: {f"{y}-{_MONTHS[name.lower()]:02d}"}),
    (_YEAR_MONTH, lambda y, m: {f"{y}-{m}"}),
)


def _date_expressions(text: str) -> tuple[list[set[str]], str]:
    """(what each date in the text can mean, the text without them)."""
    expressions: list[set[str]] = []
    rest = _one_line(text)
    for pattern, read in _DATE_READERS:

        def take(match: re.Match, read=read) -> str:
            meanings = read(*match.groups())
            if not meanings:
                return match.group()
            expressions.append(meanings)
            return " "

        rest = pattern.sub(take, rest)
    return expressions, rest


@lru_cache(maxsize=256)
def _source_dates(source: str) -> frozenset[str]:
    """Every date in the source: full, and the month of each ("2024-05")."""
    expressions, _ = _date_expressions(source)
    dates = set().union(*expressions) if expressions else set()
    return frozenset(dates | {d[:7] for d in dates})


def _facts_found(value: str, source: str) -> bool:
    """Every date and every number in the value is in the source."""
    expressions, rest = _date_expressions(value)
    known = _source_dates(source)
    if not all(meanings & known for meanings in expressions):
        return False
    return _numbers_found(re.sub(r"\b00:00(?::00)?\b", " ", rest), source)


# ---------- ids, addresses, phones, text ----------


def _id_found(value: str, source: str) -> bool:
    runs = re.findall(r"[^\W\d_]+|\d+", value.casefold())
    if not runs:
        return value.strip() in source
    pattern = r"[\s\-_/.#:]*".join(re.escape(run) for run in runs)
    return bool(re.search(rf"(?<!\w){pattern}(?!\w)", source.casefold()))


def _email_found(value: str, source: str) -> bool:
    return bool(re.search(rf"(?<![\w.+-]){re.escape(value.strip().casefold())}(?![\w-]|\.\w)", source.casefold()))


_PHONE_SEPARATOR = r"[ \t ().\-]{0,3}"  # never a line break or a slash: the next thing starts there
_PHONE_VALUE = re.compile(r"\+?[\d(][\d \t ().\-]{5,}\d")


def _one_phone_found(text: str, source: str) -> bool:
    digits = re.sub(r"\D", "", text)
    country, body = digits[:-10].lstrip("0"), digits[-10:]
    pattern = rf"(?<!\d)(?:(\+?\d{{1,3}}){_PHONE_SEPARATOR})?{_PHONE_SEPARATOR.join(body)}(?!\d)"
    for match in re.finditer(pattern, source):
        written = match.group(1) or ""
        # another country's number, when both say which country
        if country and written.startswith("+") and written[1:] != country:
            continue
        return True
    return False


def _phone_found(value: str, source: str) -> bool:
    numbers = _PHONE_VALUE.findall(value)
    return bool(numbers) and all(_one_phone_found(n, source) for n in numbers)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


@lru_cache(maxsize=256)
def _source_words(source: str) -> frozenset[str]:
    return frozenset(_words(source))


def word_overlap(value: str, source: str) -> float:
    """The share of the value's words that are in the source. Words with digits are left out: numbers and
    dates are checked exactly."""
    words = [w for w in _words(value) if not any(c.isdigit() for c in w)]
    if not words:
        return 1.0
    known = _source_words(source)
    return sum(1 for w in words if w in known) / len(words)


def _words_found(value: str, source: str) -> bool:
    _, rest = _date_expressions(value)  # "3 May 2024" may be written 03/05/2024
    return word_overlap(rest, source) >= MIN_WORD_OVERLAP


_FINDERS = {"number": _facts_found, "date": _facts_found, "id": _id_found, "email": _email_found, "phone": _phone_found}


def value_in_source(value: str, kind: str, source: str) -> bool:
    finder = _FINDERS.get(kind)
    if finder is not None:
        return finder(value, source)
    return _facts_found(value, source) and _words_found(value, source)


_EMAIL_VALUE = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
_PHONE_WITH_COUNTRY = re.compile(r"^\+\d[\d  ().\-]{8,}$")
_DATE_VALUE = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?(?:[T ].*)?$")


def infer_kind(value: str, kind: str) -> str:
    """How this value is checked: the column's kind, unless the value is plainly something else (an email
    address in a text column). "mixed" is text with numbers or dates in it ("5 years"): those must be in the
    source exactly, the words mostly."""
    text = value.strip()
    digits = sum(c.isdigit() for c in text)
    if kind == "calculated":
        return kind
    if _EMAIL_VALUE.match(text):
        return "email"
    if _PHONE_WITH_COUNTRY.match(text) or (kind == "phone" and digits >= 7):
        return "phone"
    if kind == "id" and digits:
        return "id"
    if _DATE_VALUE.match(text) or (kind == "date" and digits):
        return "date"
    if _NUMERIC_VALUE.match(text):
        return "number"
    if kind == "text" and digits >= 2 and len(text) >= 4 and re.fullmatch(r"[\w./#-]+", text) and re.search(r"[^\W\d_]", text):
        return "id"
    return "mixed" if digits else "text"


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
                reworded = kind in ("text", "mixed") and _facts_found(value, source)
                issues.append(CellIssue(index, column.name, value, not reworded))
    return issues


# ---------- files ----------


def _same_cell(expected, found) -> bool:
    if expected in ("", None):
        return found in ("", None)
    if isinstance(expected, float) and isinstance(found, (int, float)):
        return math.isclose(expected, found, rel_tol=1e-12)  # Excel keeps 17 digits of a number, openpyxl writes 16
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
        expected = [list(table.headers)] + [table.cell_values(row) for row in table.rows]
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
