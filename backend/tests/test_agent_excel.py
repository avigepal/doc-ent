"""Building a checked spreadsheet for the agent, and exporting a file's own tables. The model, the database
and the document loading are stubbed; the files are real."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

import app.agent.excel as excel
from app.agent.excel import build_spreadsheet, export_tables_of, pick_documents
from app.agent.scope import AgentScope
from app.agent.types import AgentColumn, Built, NeedsPlan, ToolProblem
from app.config import settings
from app.search.report import ReportDocument, ReportLimits
from app.search.subjects import SubjectHits

SCOPE = AgentScope("/raw", (), (), None, None, "c")
LIMITS = ReportLimits(batch_chars=5000, max_files=50, max_chars=1_000_000, notes_chars=40_000, parallel=1)
COLUMNS = [AgentColumn("Name"), AgentColumn("Amount", "number")]


class LLM:
    """Answers extraction by document name, and re-reads from a separate list."""

    def __init__(self, rows_by_name, rereads=()):
        self.rows_by_name, self.rereads = rows_by_name, list(rereads)
        self.extractions, self.reread_prompts = [], []

    def chat(self, system, user, temperature=0.2, **kwargs):
        if "not in the text" in user:
            self.reread_prompts.append(user)
            return json.dumps({"values": self.rereads.pop(0) if self.rereads else {}})
        self.extractions.append(user)
        for name, rows in self.rows_by_name.items():
            if f"Document: {name}\n" in user:
                if isinstance(rows, Exception):
                    raise rows
                return json.dumps({"rows": rows})
        return json.dumps({"rows": []})


def doc(name, text, file_id=1):
    return ReportDocument(f"/raw/hr/{name}", [("", text)], file_id)


def drive(generator):
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return stop.value, events


@pytest.fixture
def library(monkeypatch):
    holder = SimpleNamespace(documents=[], hits=SubjectHits(), passages=[])

    def ids(session, conditions):
        return [(d.file_id, d.path) for d in holder.documents]

    monkeypatch.setattr(excel, "scope_files", lambda session, scope, refs: ids(session, None) if not refs else [
        (d.file_id, d.path) for d in holder.documents if f"f{d.file_id}" in refs])
    monkeypatch.setattr(excel, "load_documents", lambda session, scope, file_ids: [
        d for d in holder.documents if d.file_id in file_ids and d.sections])
    monkeypatch.setattr(excel, "subject_hits", lambda session, scope, subject, file_ids: holder.hits)
    monkeypatch.setattr(excel, "load_subject_documents", lambda session, subjects, paths, file_ids: holder.passages)
    return holder


def build(library, llm, tmp_path, **kwargs):
    args = dict(
        request="everyone and what they got", columns=COLUMNS, one_row_per="item", refs=None, subject=None,
        sheet="People", fmt="xlsx", confirmed=False, out_dir=tmp_path / "out", limits=LIMITS,
    )  # fmt: skip
    return drive(build_spreadsheet(None, SCOPE, llm, **{**args, **kwargs}))


def cells(path):
    return [list(r) for r in load_workbook(path).active.iter_rows(values_only=True)]


def test_a_workbook_is_built_and_checked(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500", 1), doc("b.pdf", "Jane Doe got 1,200", 2)]
    llm = LLM({"a.pdf": [{"Name": "John Smith", "Amount": 500}], "b.pdf": [{"Name": "Jane Doe", "Amount": "1200"}]})
    built, events = build(library, llm, tmp_path)
    assert isinstance(built, Built) and built.fmt == "xlsx" and built.rows == 2
    assert cells(built.path) == [["Source", "Name", "Amount"], ["a.pdf", "John Smith", 500], ["b.pdf", "Jane Doe", 1200]]
    assert "Checked against the sources." in built.note and "Name, Amount" in built.note
    assert "| John Smith |" in built.note
    assert all(e["event"] == "status" for e in events)


def test_a_wrong_value_is_read_again_and_corrected(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    llm = LLM({"a.pdf": [{"Name": "John Smith", "Amount": 600}]}, rereads=[{"Amount": "500"}])
    built, _ = build(library, llm, tmp_path)
    assert cells(built.path)[1] == ["a.pdf", "John Smith", 500]
    assert len(llm.reread_prompts) == 1 and "600" in llm.reread_prompts[0] and "John Smith got 500" in llm.reread_prompts[0]
    assert "left empty" not in built.note.lower()


def test_a_value_that_stays_wrong_is_emptied_and_named(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    llm = LLM({"a.pdf": [{"Name": "John Smith", "Amount": 600}]}, rereads=[{"Amount": "700"}])
    built, _ = build(library, llm, tmp_path)
    assert cells(built.path)[1] == ["a.pdf", "John Smith", None]
    assert len(llm.reread_prompts) == 1
    assert "a.pdf" in built.note and "Amount" in built.note and "600" in built.note


def test_reworded_text_is_kept_and_named(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    llm = LLM({"a.pdf": [{"Name": "Chief accountant", "Amount": 500}]})
    built, _ = build(library, llm, tmp_path)
    assert cells(built.path)[1] == ["a.pdf", "Chief accountant", 500]
    assert "Chief accountant" in built.note.split("|")[-1]
    assert llm.reread_prompts == []


def test_a_row_left_with_only_its_source_is_dropped(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    llm = LLM({"a.pdf": [{"Name": "John Smith", "Amount": 500}, {"Amount": 999}]})
    built, _ = build(library, llm, tmp_path)
    assert built.rows == 1


def test_nothing_found_is_a_problem_for_the_model_to_solve(library, tmp_path):
    library.documents = [doc("a.pdf", "nothing")]
    with pytest.raises(ToolProblem, match="no rows"):
        build(library, LLM({}), tmp_path)
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").iterdir())


def test_columns_are_needed(library, tmp_path):
    library.documents = [doc("a.pdf", "x")]
    with pytest.raises(ToolProblem, match="Choose the columns first. Read a file or search to see what is there."):
        build(library, LLM({}), tmp_path, columns=[])


def test_one_row_per_document_merges_its_pieces(library, tmp_path):
    long = ReportDocument("/raw/a.pdf", [("", "John Smith " + "x " * 2400), ("", "got 500 " + "y " * 2400)], 1)
    library.documents = [long]

    class Pieces(LLM):
        def chat(self, system, user, temperature=0.2, **kwargs):
            return json.dumps({"rows": [{"Name": "John Smith"}] if "John Smith x" in user else [{"Amount": 500}]})

    built, _ = build(library, Pieces({}), tmp_path, one_row_per="document")
    assert cells(built.path)[1:] == [["a.pdf", "John Smith", 500]]


def test_rows_keep_the_documents_order(library, tmp_path):
    parts = [("", f"Person{i} got {i}00 " + "z " * 2300) for i in range(1, 5)]
    library.documents = [ReportDocument("/raw/a.pdf", parts, 1)]

    class Slow(LLM):
        def chat(self, system, user, temperature=0.2, **kwargs):
            import time

            number = next(i for i in range(1, 5) if f"Person{i} " in user)
            time.sleep(0.05 * (5 - number))
            return json.dumps({"rows": [{"Name": f"Person{number}", "Amount": f"{number}00"}]})

    limits = ReportLimits(batch_chars=5000, max_files=50, max_chars=1_000_000, notes_chars=1, parallel=4)
    built, _ = build(library, Slow({}), tmp_path, limits=limits)
    assert [row[1] for row in cells(built.path)[1:]] == ["Person1", "Person2", "Person3", "Person4"]


def test_a_calculated_column_is_worked_out_by_code(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith 3 items at 1,200.50")]
    columns = [AgentColumn("Qty", "number"), AgentColumn("Price", "number"), AgentColumn("Total", "calculated", "Qty * Price")]
    llm = LLM({"a.pdf": [{"Qty": 3, "Price": "1200.50", "Total": 9}]})
    built, _ = build(library, llm, tmp_path, columns=columns)
    assert cells(built.path) == [["Source", "Qty", "Price", "Total"], ["a.pdf", 3, 1200.5, 3601.5]]
    assert "Total" not in llm.extractions[0].split("Request:")[0]


def test_other_calculated_columns_are_labelled(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    columns = [AgentColumn("Name"), AgentColumn("Level", "calculated", "high or low")]
    built, _ = build(library, LLM({"a.pdf": [{"Name": "John Smith", "Level": "high"}]}), tmp_path, columns=columns)
    assert cells(built.path) == [["Source", "Name", "Level (calculated)"], ["a.pdf", "John Smith", "high"]]


def test_phone_numbers_and_ids_stay_text(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith +91 98765 43210 ref 4455667788")]
    columns = [AgentColumn("Phone", "phone"), AgentColumn("Ref", "id")]
    built, _ = build(library, LLM({"a.pdf": [{"Phone": "+919876543210", "Ref": "4455667788"}]}), tmp_path, columns=columns)
    assert cells(built.path)[1] == ["a.pdf", "+919876543210", "4455667788"]


def test_text_that_looks_like_a_formula_stays_text(library, tmp_path):
    library.documents = [doc("a.pdf", "note =cmd|'x' here")]
    llm = LLM({"a.pdf": [{"Name": "=cmd|'x'"}]})
    built, _ = build(library, llm, tmp_path)
    assert load_workbook(built.path).active["B2"].data_type == "s"
    built, _ = build(library, llm, tmp_path, fmt="csv")
    assert built.fmt == "csv" and "'=cmd" in built.path.read_text(encoding="utf-8-sig")


def test_control_characters_do_not_break_the_file(library, tmp_path):
    library.documents = [doc("a.pdf", "John\x0b Smith got 500")]
    built, _ = build(library, LLM({"a.pdf": [{"Name": "John\x0b Smith", "Amount": 500}]}), tmp_path)
    assert cells(built.path)[1][2] == 500


def test_unreadable_documents_are_named(library, tmp_path):
    garbled = " ".join(["2;/9730<5=:+7"] * 40)
    library.documents = [
        doc("good.pdf", "John Smith got 500", 1), doc("scan.pdf", garbled, 2), doc("down.pdf", "x", 3),
        ReportDocument("/raw/empty.pdf", [], 4),
    ]  # fmt: skip
    llm = LLM({"good.pdf": [{"Name": "John Smith", "Amount": 500}], "down.pdf": RuntimeError("no")})
    built, _ = build(library, llm, tmp_path)
    for name in ("scan.pdf", "down.pdf", "empty.pdf"):
        assert name in built.note
    assert "good.pdf" not in built.note.split("could not be read")[-1]


def many(n):
    return [doc(f"d{i}.pdf", f"John Smith got {i}", i) for i in range(1, n + 1)]


def test_more_than_twenty_documents_show_a_plan_first(library, tmp_path):
    library.documents = many(21)
    rows = {f"d{i}.pdf": [{"Name": "John Smith", "Amount": i}] for i in range(1, 22)}
    result, _ = build(library, LLM(rows), tmp_path)
    assert isinstance(result, NeedsPlan) and "21" in result.text and "Build it" in result.text
    assert result.args["columns"] == [{"name": "Name", "kind": "text", "hint": ""}, {"name": "Amount", "kind": "number", "hint": ""}]
    json.dumps(result.args)
    built, _ = build(library, LLM(rows), tmp_path, confirmed=True)
    assert built.rows == 21
    library.documents = many(20)
    assert isinstance(build(library, LLM(rows), tmp_path)[0], Built)


def test_too_many_documents_need_a_subject(library, tmp_path):
    library.documents = many(51)
    with pytest.raises(ToolProblem, match="51 documents"):
        build(library, LLM({}), tmp_path, confirmed=True)


def test_a_subject_reads_only_the_documents_that_mention_it(library, tmp_path):
    library.documents = many(84)
    library.hits = SubjectHits({i: f"/raw/d{i}.pdf" for i in range(1, 7)}, [{i: 1 for i in range(1, 7)}])
    rows = {f"d{i}.pdf": [{"Name": "John Smith", "Amount": i}] for i in range(1, 85)}
    llm = LLM(rows)
    built, events = build(library, llm, tmp_path, subject="John Smith")
    assert len(llm.extractions) == 6 and built.rows == 6
    assert any("6 of 84" in e["data"]["text"] for e in events)


def test_a_subject_nobody_mentions(library, tmp_path):
    library.documents = many(3)
    with pytest.raises(ToolProblem, match="No document mentions"):
        build(library, LLM({}), tmp_path, subject="Zed")


def test_a_subject_in_too_much_text_reads_the_passages_around_it(library, tmp_path):
    library.documents = [doc("d1.pdf", "John Smith got 1 " + "w " * 900, 1), doc("d2.pdf", "John Smith got 2 " + "w " * 900, 2)]
    library.hits = SubjectHits({1: "/raw/d1.pdf", 2: "/raw/d2.pdf"}, [{1: 1, 2: 1}])
    library.passages = [doc("d1.pdf", "John Smith got 1", 1)]
    limits = ReportLimits(batch_chars=5000, max_files=50, max_chars=2000, notes_chars=1, parallel=1)
    built, _ = build(library, LLM({"d1.pdf": [{"Name": "John Smith", "Amount": 1}]}), tmp_path, subject="John Smith", limits=limits)
    assert built.rows == 1 and "passages" in built.note


def test_too_much_text_without_a_subject(library, tmp_path):
    library.documents = [doc("a.pdf", "x" * 5000)]
    limits = ReportLimits(batch_chars=5000, max_files=50, max_chars=2000, notes_chars=1, parallel=1)
    with pytest.raises(ToolProblem, match="too large"):
        build(library, LLM({}), tmp_path, limits=limits)


def test_no_readable_documents(library, tmp_path):
    with pytest.raises(ToolProblem, match="no readable documents"):
        build(library, LLM({}), tmp_path)


def test_a_file_that_fails_its_check_is_not_delivered(library, tmp_path, monkeypatch):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    monkeypatch.setattr(excel, "check_workbook", lambda path, tables: ["cell A2 differs"])
    with pytest.raises(ToolProblem, match="cell A2 differs"):
        build(library, LLM({"a.pdf": [{"Name": "John Smith", "Amount": 500}]}), tmp_path)
    assert list((tmp_path / "out").iterdir()) == []


def test_the_models_choice_is_stated(library, tmp_path):
    library.documents = [doc("a.pdf", "John Smith got 500")]
    built, _ = build(library, LLM({"a.pdf": [{"Name": "John Smith"}]}), tmp_path, assumption="one row per payment")
    assert "one row per payment" in built.note


# ---------- a file's own tables ----------

THREE_TABLES = """# Report

## Sales
| Item | Qty |
|---|---|
| Pen | 3 |
| Ink | 1,200 |

## Staff
| Name |
|---|
| Asha |

text

| A | B |
|---|---|
| 1 | 2 |
"""


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    for sub in ("raw/hr", "converted/hr"):
        (tmp_path / sub).mkdir(parents=True)
    return tmp_path


def use(monkeypatch, path, mime="application/pdf"):
    record = SimpleNamespace(id=12, path=str(path), mime_type=mime)
    monkeypatch.setattr(excel, "resolve_docs", lambda session, scope, refs: [record])


def test_a_documents_tables_become_sheets(data, monkeypatch, tmp_path):
    (data / "converted/hr/r.md").write_text(THREE_TABLES, encoding="utf-8")
    use(monkeypatch, data / "raw/hr/r.pdf")
    built = export_tables_of(None, SCOPE, ref="f12", fmt="xlsx", out_dir=tmp_path / "out")
    book = load_workbook(built.path)
    assert book.sheetnames == ["Sales", "Staff", "Table 3"]
    assert [list(r) for r in book["Sales"].iter_rows(values_only=True)] == [["Item", "Qty"], ["Pen", 3], ["Ink", 1200]]
    assert "3 tables" in built.note and built.path.name == "r-tables.xlsx"


def test_several_tables_as_csv_are_a_zip(data, monkeypatch, tmp_path):
    (data / "converted/hr/r.md").write_text(THREE_TABLES, encoding="utf-8")
    use(monkeypatch, data / "raw/hr/r.pdf")
    built = export_tables_of(None, SCOPE, ref="f12", fmt="csv", out_dir=tmp_path / "out")
    assert built.path.suffix == ".zip" and built.fmt == "zip"


def _workbook(path):
    book = Workbook()
    book.active.title = "Q1"
    for row in [["Item", "Cost"], ["Pen", 2.5], [None, None], ["Ink", 10]]:
        book.active.append(row)
    book.create_sheet("Empty")
    book.create_sheet("Q2").append(["X"])
    book.save(path)


def test_an_excel_file_is_read_from_the_original(data, monkeypatch, tmp_path):
    _workbook(data / "raw/hr/b.xlsx")
    use(monkeypatch, data / "raw/hr/b.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    tables = excel.tables_of(None, SCOPE, "f12")
    assert [(t.title, t.headers, t.rows) for t in tables] == [
        ("Q1", ["Item", "Cost"], [["Pen", "2.5"], ["Ink", "10"]]),
        ("Q2", ["X"], []),
    ]
    built = export_tables_of(None, SCOPE, ref="f12", fmt="csv", out_dir=tmp_path / "out")
    assert built.path.suffix == ".zip"


def test_an_old_xls_is_converted_first(data, monkeypatch, tmp_path):
    (data / "raw/hr/b.xls").write_bytes(b"old")
    use(monkeypatch, data / "raw/hr/b.xls", "application/vnd.ms-excel")

    def convert(source, target, work_dir):
        assert target == "xlsx" and source.suffix == ".xls" and source != data / "raw/hr/b.xls"
        out = Path(work_dir) / "b.xlsx"
        _workbook(out)
        return out

    monkeypatch.setattr(excel, "convert_with_libreoffice", convert)
    assert [t.title for t in excel.tables_of(None, SCOPE, "f12")] == ["Q1", "Q2"]


def test_a_made_file_can_be_exported_again(monkeypatch, tmp_path):
    path = tmp_path / "People.xlsx"
    _workbook(path)
    monkeypatch.setattr(
        excel, "resolve_made", lambda session, scope, ref, made_ids=(): SimpleNamespace(id=5, stored_path=str(path), fmt="xlsx")
    )
    built = export_tables_of(None, SCOPE, ref="g5", fmt="csv", out_dir=tmp_path / "out")
    assert built.path.suffix == ".zip"


def test_a_csv_is_read_as_it_is(data, monkeypatch):
    (data / "raw/hr/c.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    use(monkeypatch, data / "raw/hr/c.csv", "text/csv")
    assert [(t.headers, t.rows) for t in excel.tables_of(None, SCOPE, "f12")] == [(["a", "b"], [["1", "2"]])]


def test_no_tables_is_a_problem_for_the_model_to_solve(data, monkeypatch, tmp_path):
    (data / "converted/hr/r.md").write_text("just text", encoding="utf-8")
    use(monkeypatch, data / "raw/hr/r.pdf")
    with pytest.raises(ToolProblem, match="no tables"):
        export_tables_of(None, SCOPE, ref="f12", fmt="xlsx", out_dir=tmp_path / "out")


def test_a_file_that_is_not_converted_yet(data, monkeypatch, tmp_path):
    use(monkeypatch, data / "raw/hr/r.pdf")
    with pytest.raises(ToolProblem, match="processing"):
        export_tables_of(None, SCOPE, ref="f12", fmt="xlsx", out_dir=tmp_path / "out")


# ---------- found in review ----------


def test_a_calculated_column_reads_its_numbers_properly(library, tmp_path):
    library.documents = [doc("a.pdf", "Qty 2 price Rs. 1200 loss (500) and 1.200 pieces")]
    columns = [AgentColumn("Qty", "number"), AgentColumn("Price", "number"), AgentColumn("Total", "calculated", "Qty * Price")]
    for price, total in [("Rs. 1200", 2400), ("(500)", -1000), ("1.200", None)]:  # 1.200 can be read two ways
        built, _ = build(library, LLM({"a.pdf": [{"Qty": 2, "Price": price}]}), tmp_path, columns=columns)
        assert cells(built.path)[1][3] == total


def test_stopping_stops_the_second_reads(library, tmp_path):
    library.documents = [doc("a.pdf", "nothing matches")]
    llm = LLM({"a.pdf": [{"Name": "nothing", "Amount": 1000 + i} for i in range(60)]})
    generator = build_spreadsheet(
        None, SCOPE, llm, request="x", columns=COLUMNS, one_row_per="item", refs=None, subject=None, sheet="S", fmt="xlsx",
        confirmed=True, out_dir=tmp_path / "out", limits=LIMITS,
    )  # fmt: skip
    for event in generator:
        if "again" in event["data"]["text"] and llm.reread_prompts:
            break
    generator.close()
    stopped_at = len(llm.reread_prompts)
    assert stopped_at < 10
    import time

    time.sleep(0.2)
    assert len(llm.reread_prompts) <= stopped_at + 1


def test_documents_left_out_of_a_big_subject_are_counted(library, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "report_subject_max_files", 3)
    library.documents = many(8)
    library.hits = SubjectHits({i: f"/raw/d{i}.pdf" for i in range(1, 6)}, [{i: 1 for i in range(1, 6)}])
    rows = {f"d{i}.pdf": [{"Name": "John Smith", "Amount": i}] for i in range(1, 9)}
    built, events = build(library, LLM(rows), tmp_path, subject="John Smith")
    assert any("Found John Smith in 5 of 8" in e["data"]["text"] for e in events)
    assert "best 3 of the 5 documents" in built.note
    monkeypatch.setattr(settings, "report_confirm_above", 2)
    plan, _ = build(library, LLM(rows), tmp_path, subject="John Smith")
    assert "best 3 of the 5 documents" in plan.text


def test_decimals_from_excel_survive_an_export(data, monkeypatch, tmp_path):
    book = Workbook()
    for row in [["N"], [0.1 + 0.2], [1234.56 + 1e-13], [100 / 3]]:
        book.active.append(row)
    book.save(data / "raw/hr/n.xlsx")
    use(monkeypatch, data / "raw/hr/n.xlsx")
    assert export_tables_of(None, SCOPE, ref="f12", fmt="xlsx", out_dir=tmp_path / "out").rows == 3


def test_text_too_long_for_a_cell_is_cut_and_said(data, monkeypatch, tmp_path):
    (data / "raw/hr/c.csv").write_text("a\n" + "x" * 40_000 + "\n", encoding="utf-8")
    use(monkeypatch, data / "raw/hr/c.csv", "text/csv")
    built = export_tables_of(None, SCOPE, ref="f12", fmt="xlsx", out_dir=tmp_path / "out")
    assert "1 cell" in built.note and "32,767" in built.note and "same tables, rows and cells" not in built.note


def test_tables_with_hindi_titles_export_to_csv(data, monkeypatch, tmp_path):
    import zipfile

    (data / "converted/hr/r.md").write_text("## बिक्री\n| a |\n|---|\n| 1 |\n\n## कर्मचारी\n| b |\n|---|\n| 2 |\n", encoding="utf-8")
    use(monkeypatch, data / "raw/hr/r.pdf")
    built = export_tables_of(None, SCOPE, ref="f12", fmt="csv", out_dir=tmp_path / "out")
    with zipfile.ZipFile(built.path) as bundle:
        assert bundle.namelist() == ["बिक्री.csv", "कर्मचारी.csv"]
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["r-tables.zip"]


def test_a_semicolon_csv_and_a_windows_encoding_are_read(data, monkeypatch):
    (data / "raw/hr/c.csv").write_text("name;price\nA;1,5\nB;2,5\n", encoding="utf-8")
    use(monkeypatch, data / "raw/hr/c.csv", "text/csv")
    assert excel.tables_of(None, SCOPE, "f12")[0].rows == [["A", "1,5"], ["B", "2,5"]]
    (data / "raw/hr/c.csv").write_bytes("name,city\nJosé,Málaga\n".encode("cp1252"))
    assert excel.tables_of(None, SCOPE, "f12")[0].rows == [["José", "Málaga"]]
    (data / "raw/hr/c.csv").write_text('name,note\nA,"x; y; z"\n', encoding="utf-8")
    assert excel.tables_of(None, SCOPE, "f12")[0].rows == [["A", "x; y; z"]]
