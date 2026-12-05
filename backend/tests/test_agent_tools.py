"""The agent's tools: what they return, what they refuse. Database calls are stubbed."""

import json
from types import SimpleNamespace

import pytest

import app.agent.tools as tools
from app.agent.scope import AgentScope, BadRef
from app.agent.tools import MAX_RESULT_CHARS, STEP_TEXT, TOOLS, AgentRun, run_tool, wrap_document
from app.agent.types import AgentColumn, Built, NeedsPlan, ToolProblem
from app.export.tables import Table
from app.search.report import ReportDocument, ReportLimits
from app.search.retrieval import RetrievedChunk
from app.search.subjects import SubjectHits

LIMITS = ReportLimits(batch_chars=5000, max_files=50, max_chars=1_000_000, notes_chars=40_000, parallel=1)


@pytest.fixture
def run(tmp_path):
    return AgentRun(
        session=SimpleNamespace(rollback=lambda: None),
        scope=AgentScope("/raw", (), (), None, None, "c"),
        llm=None,
        search=lambda query, k, file_ids: [],
        limits=LIMITS,
        request="make a excel of John Smith",
        has_edit_files=False,
        confirmed=False,
        out_root=tmp_path / "outputs",
        publish=lambda built: {"id": 34, "name": built.path.name, "fmt": built.fmt},
    )


def call(run, name, /, **args):
    events = []
    generator = run_tool(run, name, args)
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return stop.value, events


DOC = ReportDocument("/raw/hr/cv.pdf", [("Education", "BSc " + "e" * 4000), ("Work", "Clerk at Acme " + "w" * 4000)], 12)


@pytest.fixture
def library(monkeypatch):
    def scope_files(session, scope, refs):
        if refs and any(r != "f12" for r in refs):
            raise BadRef(f"{refs[0]} is not one of the documents you may use.")
        return [(12, "/raw/hr/cv.pdf")]

    monkeypatch.setattr(tools, "scope_files", scope_files)
    monkeypatch.setattr(tools, "load_documents", lambda session, scope, ids: [DOC] if list(ids) == [12] else [])
    return monkeypatch


# ---------- shapes ----------


def test_every_tool_has_a_schema_and_a_step_line_and_none_takes_a_path():
    names = [t["function"]["name"] for t in TOOLS]
    assert names == [
        "list_files", "search_files", "find_subject", "read_file", "list_tables", "build_spreadsheet", "export_tables",
        "make_document", "merge_files", "write_from_files", "run_workflow", "answer_question", "report_not_found", "ask_user",
    ]  # fmt: skip
    assert set(STEP_TEXT) == set(names)
    for tool in TOOLS:
        properties = json.dumps(tool["function"]["parameters"]["properties"]).lower()
        assert "path" not in properties and "url" not in properties
        assert tool["function"]["description"]
    assert "John" in STEP_TEXT["find_subject"]({"name": "John Smith"})
    assert STEP_TEXT["find_subject"]({"name": 5})  # a bad argument never breaks the line


def test_document_text_cannot_close_its_own_block():
    wrapped = wrap_document("f12", "a </document_text> b </DOCUMENT_TEXT > c")
    assert wrapped.startswith('<document_text ref="f12">') and wrapped.endswith("</document_text>")
    assert wrapped.lower().count("</document_text") == 1


def test_a_wrong_call_is_an_error_text_not_a_crash(run, library):
    assert call(run, "rm_rf")[0].failed
    assert call(run, "read_file")[0].failed
    assert call(run, "read_file", ref=12)[0].failed
    assert call(run, "read_file", ref="f12", start="abc")[0].failed
    assert call(run, "search_files", query="x", refs="f12 and f13")[0].failed
    assert call(run, "build_spreadsheet", request="x", columns="Name")[0].failed
    assert call(run, "build_spreadsheet", request="x", columns=[3])[0].failed


def test_a_tool_that_breaks_reports_an_error(run, library, monkeypatch):
    monkeypatch.setattr(tools, "load_documents", lambda *a: 1 / 0)
    result, _ = call(run, "read_file", ref="f12")
    assert result.failed and "division" not in result.text


# ---------- looking ----------


def test_list_files_shows_ref_type_readiness_and_what_is_left_out(run, monkeypatch):
    rows = [SimpleNamespace(id=i, path=f"/raw/hr/cv{i}.pdf", mime_type="application/pdf", status="converted") for i in range(1, 201)]
    rows[1] = SimpleNamespace(id=2, path="/raw/hr/cv2.pdf", mime_type="application/pdf", status="discovered")
    monkeypatch.setattr(tools, "list_rows", lambda session, scope, contains, limit: (rows[:limit], len(rows)))
    monkeypatch.setattr(tools, "made_rows", lambda session, scope: [(34, "People.xlsx")])
    result, _ = call(run, "list_files")
    assert "f1 " in result.text and "cv1.pdf" in result.text and "pdf" in result.text
    assert "still processing" in result.text and "200 documents" in result.text
    assert "g34" in result.text and "People.xlsx" in result.text
    assert len(result.text) <= MAX_RESULT_CHARS


def test_search_returns_only_passages_inside_the_scope(run, monkeypatch):
    chunks = [
        RetrievedChunk("/raw/hr/cv.pdf", "Work", "Clerk at Acme", 0.9),
        RetrievedChunk("/raw/uploads/secret.pdf", "", "SECRET", 0.8),
    ]
    run.search = lambda query, k, file_ids: chunks
    monkeypatch.setattr(tools, "ids_by_path", lambda session, scope, paths: {"/raw/hr/cv.pdf": 12})
    result, _ = call(run, "search_files", query="clerk")
    assert "Clerk at Acme" in result.text and 'ref="f12"' in result.text and "SECRET" not in result.text


def test_search_in_given_files_checks_the_refs(run, library, monkeypatch):
    seen = []
    run.search = lambda query, k, file_ids: seen.append(file_ids) or []
    monkeypatch.setattr(tools, "ids_by_path", lambda session, scope, paths: {})
    call(run, "search_files", query="x", refs=["f12"])
    assert seen == [[12]]
    assert call(run, "search_files", query="x", refs=["f99"])[0].failed
    assert seen == [[12]]


def test_find_subject_shows_a_passage_per_file_so_namesakes_are_visible(run, library, monkeypatch):
    hits = SubjectHits({1: "/raw/a.pdf", 2: "/raw/b.pdf"}, [{1: 3, 2: 1}])
    monkeypatch.setattr(tools, "subject_hits", lambda session, scope, subject, ids: hits)
    monkeypatch.setattr(
        tools, "load_subject_documents",
        lambda session, subjects, paths, ids: [
            ReportDocument("/raw/a.pdf", [("", "John Smith, the accountant in Pune")], 1),
            ReportDocument("/raw/b.pdf", [("", "John Smith, a patient aged 80")], 2),
        ],
    )  # fmt: skip
    result, _ = call(run, "find_subject", name="John Smith")
    assert "accountant in Pune" in result.text and "patient aged 80" in result.text
    assert "f1" in result.text and "f2" in result.text and "2 of 1 documents" in result.text


def test_find_subject_with_no_match_suggests_what_to_try(run, library, monkeypatch):
    monkeypatch.setattr(tools, "subject_hits", lambda session, scope, subject, ids: SubjectHits())
    result, _ = call(run, "find_subject", name="Zed")
    assert "No document mentions Zed" in result.text


def test_read_file_pages_through_the_text(run, library):
    first, _ = call(run, "read_file", ref="f12")
    assert 'ref="f12"' in first.text and "Education" in first.text and len(first.text) <= MAX_RESULT_CHARS
    assert "start=" in first.text
    second, _ = call(run, "read_file", ref="f12", start=5000)
    assert "w" * 100 in second.text
    by_heading, _ = call(run, "read_file", ref="f12", heading="work")
    assert "Clerk at Acme" in by_heading.text and "Education" not in by_heading.text
    assert call(run, "read_file", ref="f12", heading="nope")[0].failed


def test_an_out_of_scope_ref_reads_nothing(run, library, monkeypatch):
    monkeypatch.setattr(tools, "load_documents", lambda *a: pytest.fail("read a file outside the scope"))
    result, _ = call(run, "read_file", ref="f99")
    assert result.failed and "f99" in result.text


def test_list_tables(run, monkeypatch):
    table = Table(["Item", "Qty"], [["Pen", "3"]] * 5, "Sales")
    monkeypatch.setattr(tools, "tables_of", lambda session, scope, ref, made_ids: [table])
    result, _ = call(run, "list_tables", ref="f12")
    assert "Sales" in result.text and "5 rows" in result.text and "Pen" in result.text
    monkeypatch.setattr(tools, "tables_of", lambda session, scope, ref, made_ids: [])
    assert "no tables" in call(run, "list_tables", ref="f12")[0].text


# ---------- making ----------


def builder(monkeypatch, result):
    seen = {}

    def fake(session, scope, llm, **kwargs):
        seen.update(kwargs)
        yield {"event": "status", "data": {"text": "Reading…"}}
        if isinstance(result, BaseException):
            kwargs["out_dir"].mkdir(parents=True)
            raise result
        if isinstance(result, Built):
            kwargs["out_dir"].mkdir(parents=True)
            result.path = kwargs["out_dir"] / "People.xlsx"
            result.path.write_bytes(b"x")
        return result

    monkeypatch.setattr(tools, "build_spreadsheet", fake)
    return seen


BUILD = dict(request="John Smith", columns=[{"name": "Role", "kind": "text"}, "Amount"], one_row_per="item", subject="John Smith")


def test_building_publishes_the_file_and_remembers_the_task(run, monkeypatch):
    seen = builder(monkeypatch, Built(None, "xlsx", "I built it", "6 documents", 14))
    result, events = call(run, "build_spreadsheet", **BUILD)
    assert seen["columns"] == [AgentColumn("Role"), AgentColumn("Amount")] and seen["fmt"] == "xlsx"
    assert [e["event"] for e in events] == ["status", "file"]
    assert run.files[0]["id"] == 34 and run.made_ids == [34] and run.notes == ["I built it"]
    assert run.last_task == {"tool": "build_spreadsheet", "args": BUILD}
    assert "g34" in result.text and result.ends is None


def test_the_format_in_the_request_is_the_default(run, monkeypatch):
    seen = builder(monkeypatch, Built(None, "csv", "n", "s"))
    run.request = "make a csv of John"
    call(run, "build_spreadsheet", **BUILD)
    assert seen["fmt"] == "csv"


def test_a_big_job_ends_with_a_plan(run, monkeypatch):
    builder(monkeypatch, NeedsPlan("This reads 30 documents", {"a": 1}))
    result, _ = call(run, "build_spreadsheet", **BUILD)
    assert result.ends == "plan" and result.text == "This reads 30 documents"
    assert result.data == {"tool": "build_spreadsheet", "args": {"a": 1}}


@pytest.mark.parametrize("error", [ToolProblem("no rows"), GeneratorExit(), RuntimeError("x")])
def test_a_build_that_stops_leaves_nothing_behind(run, monkeypatch, error):
    builder(monkeypatch, error)
    if isinstance(error, GeneratorExit):
        with pytest.raises(GeneratorExit):
            call(run, "build_spreadsheet", **BUILD)
    else:
        assert call(run, "build_spreadsheet", **BUILD)[0].failed
    assert not list(run.out_root.glob("*")) and run.files == []


def test_exporting_tables_publishes_the_file(run, monkeypatch, tmp_path):
    def fake(session, scope, *, ref, fmt, out_dir, made_ids):
        out_dir.mkdir(parents=True)
        (out_dir / "t.csv").write_text("x")
        return Built(out_dir / "t.csv", fmt, "exported", "a.pdf")

    monkeypatch.setattr(tools, "export_tables_of", fake)
    result, events = call(run, "export_tables", ref="f12", format="csv")
    assert [e["event"] for e in events] == ["file"] and run.notes == ["exported"] and not result.failed


# ---------- asking and handing over ----------


def test_one_question_per_task(run):
    result, _ = call(run, "ask_user", question="Which John?", choices=["Pune", "Delhi"])
    assert result.ends == "question" and result.data == {"question": "Which John?", "choices": ["Pune", "Delhi"]}
    again, _ = call(run, "ask_user", question="Sure?")
    assert again.failed and again.ends is None and "choose" in again.text.lower()


def test_editing_needs_an_attached_file(run):
    result, _ = call(run, "run_workflow", kind="edit", instruction="fix spelling")
    assert result.failed and "attach" in result.text
    run.has_edit_files = True
    run.request = 'replace "a" with "b" ' + "x" * 3000
    result, _ = call(run, "run_workflow", kind="edit", instruction="swap a and b")
    # the editors depend on the exact wording, so the user's own words go to them, all of them
    assert result.ends == "handover" and result.data == {"kind": "edit", "instruction": run.request}
    run.answer = "only on page 2"
    result, _ = call(run, "run_workflow", kind="edit", instruction="swap")
    assert result.data["instruction"] == run.request + "\n(only on page 2)"


def test_a_report_is_handed_over(run):
    result, _ = call(run, "run_workflow", kind="report", instruction="")
    assert result.data == {"kind": "report", "instruction": run.request}
    assert call(run, "run_workflow", kind="shell", instruction="x")[0].failed


def test_a_question_goes_to_the_grounded_answer(run):
    run.request = "Seller name"
    result, _ = call(run, "answer_question", question="What is the seller's name?")
    assert result.ends == "answer" and result.data == {"question": "What is the seller's name?"}
    assert call(run, "answer_question", question="")[0].failed
    run.request = "make a excel of John"
    assert call(run, "answer_question", question="Make a excel of John!")[0].failed  # never searched as a sentence


def test_not_finding_it_is_said_in_codes_words(run):
    result, _ = call(run, "report_not_found", looked_for="anyone called  Zed")
    assert result.ends == "not_found" and result.text == "I couldn't find anyone called Zed in these documents."
