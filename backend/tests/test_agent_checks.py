"""Checks made by code before a file is shown: values against their source, and the file itself."""

import pytest
from openpyxl import load_workbook

from app.agent.checks import CellIssue, check_csv, check_workbook, find_issues, infer_kind, value_in_source, word_overlap
from app.agent.types import AgentColumn
from app.export.tables import Table, write_csv, write_xlsx


@pytest.mark.parametrize(
    "value,kind,source",
    [
        ("120000", "number", "Salary 1,20,000 per year"),
        ("1200000", "number", "about 1.2 million"),
        ("-500", "number", "Loss (500)"),
        ("1200.50", "number", "1.200,50 EUR"),
        ("0.45", "number", "45%"),
        ("45", "number", "45 %"),
        ("1200000", "number", "12 lakh"),
        ("1200", "number", "Total: $1,200.00"),
        ("12.5", "number", "12,5 kg"),
        ("1200", "number", "1 200 people"),
        ("3", "number", "three partners"),
        ("₹1,20,000", "number", "Rs 120000"),
        ("2024-05-03", "date", "3 May 2024"),
        ("2024-05-03", "date", "May 3rd, 2024"),
        ("2024-05-03", "date", "03/05/2024"),
        ("2024-05-03", "date", "05/03/2024"),
        ("2024-05-03", "date", "3-May-24"),
        ("2024-05-03", "date", "dated 2024/05/03"),
        ("2024-05", "date", "May 2024"),
        ("2024", "date", "in 2024"),
        ("INV-0012", "id", "Invoice inv 0012"),
        ("a.b@x.org", "email", "Mail: A.B@X.ORG"),
        ("+919876543210", "phone", "+91 98765 43210"),
        ("98765-43210", "phone", "call (+91) 98765 43210 now"),
    ],
)
def test_found(value, kind, source):
    assert value_in_source(value, kind, source)


@pytest.mark.parametrize(
    "value,kind,source",
    [
        ("121000", "number", "1,20,000"),
        ("20", "number", "1,20,000"),
        ("-500", "number", "500"),
        ("2024-05-04", "date", "3 May 2024"),
        ("2024-06", "date", "May 2024"),
        ("INV-001", "id", "INV-0012"),
        ("b@x.org", "email", "a.b@x.org"),
        ("9876543210", "phone", "98765 43211"),
        ("5", "number", ""),
    ],
)
def test_not_found(value, kind, source):
    assert not value_in_source(value, kind, source)


@pytest.mark.parametrize(
    "value,kind,expected",
    [
        ("12.5", "text", "number"),
        ("1,200", "text", "number"),
        ("x@y.com", "text", "email"),
        ("2024-05-03", "text", "date"),
        ("INV-0012", "text", "id"),
        ("Senior clerk", "number", "text"),
        ("5 years", "number", "mixed"),
        ("not given", "date", "text"),
        ("Q4", "text", "mixed"),
        ("12", "calculated", "calculated"),
    ],
)
def test_the_kind_follows_the_value(value, kind, expected):
    assert infer_kind(value, kind) == expected


def test_word_overlap():
    assert word_overlap("senior clerk", "He is a Senior Clerk.") == 1.0
    assert word_overlap("marketing director", "He is a senior clerk.") == 0.0


COLUMNS = [AgentColumn("Name"), AgentColumn("Amount", "number"), AgentColumn("Net", "calculated")]


def test_wrong_exact_values_and_unfounded_text_are_issues():
    rows = [
        {"Name": "John Smith", "Amount": "500", "Net": "999"},
        {"Name": "Jane Doe", "Amount": "700", "Net": ""},
        {"Name": "John Smith", "Amount": "", "Net": ""},
        {"Name": "yes", "Amount": "", "Net": ""},
    ]
    issues = find_issues(rows, COLUMNS, ["John Smith got 500", "John Smith got 600", "John Smith", "nothing here"])
    assert issues == [CellIssue(1, "Name", "Jane Doe", False), CellIssue(1, "Amount", "700", True)]


TABLE = Table(["Name", "Amount", "Note"], [["A", "1,200", "=1+1"], ["B", "45%", "x"]], title="T")


def test_a_good_workbook_has_no_problems(tmp_path):
    assert check_workbook(write_xlsx([TABLE], tmp_path / "a.xlsx"), [TABLE]) == []


def test_a_missing_row_a_changed_cell_and_an_unreadable_file_are_problems(tmp_path):
    path = write_xlsx([TABLE], tmp_path / "a.xlsx")
    book = load_workbook(path)
    book.active["A2"] = "Z"
    book.save(path)
    assert any("A2" in p for p in check_workbook(path, [TABLE]))
    book.active.delete_rows(3)
    book.save(path)
    assert any("rows" in p for p in check_workbook(path, [TABLE]))
    assert check_workbook(path, [TABLE, TABLE]) != []
    path.write_bytes(b"not a workbook")
    assert len(check_workbook(path, [TABLE])) == 1
    assert len(check_workbook(tmp_path / "none.xlsx", [TABLE])) == 1


def test_csv_files_are_checked(tmp_path):
    path = write_csv([TABLE], tmp_path / "a.csv")
    assert check_csv(path, [TABLE]) == []
    other = Table(["P", "Q"], [["1", "2"]], title="Other")
    assert check_csv(write_csv([TABLE, other], tmp_path / "b.csv"), [TABLE, other]) == []
    path.write_text("Name,Amount,Note\nA,1\nB,2,3\n", encoding="utf-8")
    assert any("row 2" in p for p in check_csv(path, [TABLE]))


def test_numbers_beside_each_other_are_both_found():
    assert value_in_source("200", "number", "rooms 3 200 sqft")
    assert value_in_source("3", "number", "rooms 3\n200 sqft")


def test_long_runs_of_spaces_do_not_slow_the_check_down():
    import time

    started = time.monotonic()
    assert not value_in_source("5", "number", "(" + " " * 20_000 + "x")
    assert time.monotonic() - started < 2


# ---------- values with units, several numbers, or words around them ----------


@pytest.mark.parametrize(
    "value,kind,source",
    [
        ("500 USD", "number", "600 USD"),
        ("1.3 million", "number", "1.2 million"),
        ("5 lakh", "number", "6 lakh"),
        ("12,50,000/-", "number", "10,50,000/-"),
        ("45 days", "number", "30 days"),
        ("4 May 2024", "text", "3 May 2024"),
        ("04/05/2024", "text", "03/05/2024"),
        ("98765 43211", "number", "98765 43210"),
        ("1234 5678 9999", "text", "1234 5678 9012"),
        ("9876543211", "number", "9876543210"),
        ("12345678901234567", "number", "12345678901234568"),
        ("2024-05-03 to 2024-09-10", "date", "from 3 May 2024 to 10 June 2024"),
        ("1,20,000 - 1,60,000", "number", "1,20,000 - 1,50,000"),
        ("paid 900 on time", "text", "paid 600 on time"),
        ("a@x.com", "email", "write to a@x.com.au"),
        ("+449876543210", "phone", "+91 98765 43210"),
        ("9876543210, 9876543299", "phone", "9876543210"),
    ],
)
def test_a_wrong_number_or_date_is_never_taken_as_text(value, kind, source):
    [issue] = find_issues([{"A": value}], [AgentColumn("A", kind)], [source])
    assert issue.exact


@pytest.mark.parametrize(
    "value,kind,source",
    [
        ("600 USD", "number", "USD 600"),
        ("1.2 million", "number", "1.2 million people"),
        ("10,50,000/-", "number", "Rs. 10,50,000/-"),
        ("30 days", "number", "thirty days"),
        ("25 days", "text", "within twenty-five days"),
        ("1st floor", "text", "on the first floor"),
        ("3 May 2024", "text", "dated 03/05/2024"),
        ("2024-05-03 to 2024-06-10", "date", "from 3 May 2024 to 10 June 2024"),
        ("2024-05-03", "date", "3 May'24"),
        ("2024-05-03", "date", "03 / 05 / 2024"),
        ("1234 5678 9012", "text", "1234 5678 9012"),
        ("Q4", "text", "in Q4"),
        ("COVID-19", "text", "covid 19"),
        ("9876543210", "phone", "Phone: 98765 43210\n12 MG Road"),
        ("9876543210", "phone", "9876543210 400001"),
        ("9876543210", "phone", "98765 43210 / 98765 43211"),
        ("9876543210, 9876543211", "phone", "98765 43210 / 98765 43211"),
        ("+919876543210", "phone", "+91-98765-43210\n2. Next"),
        ("+919876543210", "phone", "98765 43210"),
        ("09876543210", "phone", "98765 43210"),
        ("+919876543210", "text", "+91 98765 43210"),
        ("a@x.com", "email", "Write to a@x.com. Thanks"),
    ],
)
def test_a_right_value_is_kept_however_it_is_written(value, kind, source):
    assert find_issues([{"A": value}], [AgentColumn("A", kind)], [source]) == []


def test_a_unit_written_differently_is_only_worth_a_look():
    assert find_issues([{"A": "5 m"}], [AgentColumn("A", "number")], ["5 metres"]) == [CellIssue(0, "A", "5 m", False)]


def test_the_number_behind_a_cell():
    from decimal import Decimal

    from app.agent.checks import single_number

    for text, number in [("Rs. 1200", 1200), ("(500)", -500), ("2 lakh", 200000), ("1,200.50", Decimal("1200.5")), ("3 kg", 3), ("-4", -4)]:
        assert single_number(text) == number
    assert single_number("1.200,50") == Decimal("1200.5")
    for text in ("", "n/a", "500-600", "1.200", "5 m", "45%"):  # none, two, or more than one reading
        assert single_number(text) is None


def test_floats_written_by_excel_are_the_same_number(tmp_path):
    table = Table(["N"], [["0.30000000000000004"], ["1234.5600000000001"], ["33.333333333333336"]])
    assert check_workbook(write_xlsx([table], tmp_path / "f.xlsx"), [table]) == []
