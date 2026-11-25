"""agent_stream: scope, pending answers, the loop, the fallback, and what is saved."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.agent.runner as runner
import app.agent.tools as tools
from app.agent.loop import Outcome
from app.agent.runner import agent_stream, pending_answer
from app.agent.types import Built
from app.config import settings
from app.conversation.state import ChatState
from app.main import QuestionRequest

PENDING = {"kind": "question", "request": "make a excel of John", "question": "Which John?", "choices": ["Add both", "Delhi"]}


@pytest.fixture
def world(monkeypatch, tmp_path):
    holder = SimpleNamespace(
        state=ChatState("c"), saved=[], runs=[], outcomes=[Outcome("done", "ok")], fallbacks=[Outcome("done", "planned")],
        exports=[], loops=0, fell_back=0, export_rows={}, required=0, searches=[],
    )  # fmt: skip

    def save(session, cid, **fields):
        holder.saved.append(fields)
        for key, value in fields.items():
            setattr(holder.state, key, value)

    def loop(run, context):
        holder.loops += 1
        holder.runs.append((run, context))
        yield {"event": "step", "data": {"id": 1, "text": "Looking", "state": "done"}}
        outcome = holder.outcomes.pop(0) if len(holder.outcomes) > 1 else holder.outcomes[0]
        return outcome(run) if callable(outcome) else outcome

    def fallback(run, context, steps=None):
        holder.fell_back += 1
        holder.runs.append((run, context))
        if False:
            yield
        return holder.fallbacks[0]

    def record(session, **kw):
        holder.exports.append(kw)
        return 34

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(runner, "load_state", lambda session, cid: holder.state)
    monkeypatch.setattr(runner, "save_state", save)
    monkeypatch.setattr(runner, "conversation_context", lambda session, cid, before: "Earlier: payroll")
    monkeypatch.setattr(runner, "run_loop", loop)
    monkeypatch.setattr(runner, "run_fallback", fallback)
    monkeypatch.setattr(runner, "record_export", record)
    monkeypatch.setattr(runner, "scope_question", lambda: ("Which documents should I use?", ["All documents", "HR"]))
    monkeypatch.setattr(
        runner, "scope_from_answer",
        lambda a: {"all documents": {"all": True}, "hr": {"folders": ["HR"]}}.get(a.lower()),
    )  # fmt: skip
    monkeypatch.setattr("app.agent.scope.existing_files", lambda session, ids: list(ids))
    holder.session = SimpleNamespace(get=lambda model, i: holder.export_rows.get(i), rollback=lambda: None)
    holder.tmp = tmp_path
    return holder


def stream(world, question="make a excel of John", pending=None, **payload):
    request = QuestionRequest(question=question, conversation_id="c", **payload)

    def require():
        world.required += 1

    def search(query, scope):
        world.searches.append((query, scope.folders))
        yield {"event": "token", "data": {"text": "searched"}}

    return agent_stream(world.session, request, question=question, pending=pending, require_model=require, search_answer=search)


def events_of(events, name):
    return [e["data"] for e in events if e["event"] == name]


def text(events):
    return "".join(d["text"] for d in events_of(events, "token"))


# ---------- is this message an answer? ----------


@pytest.mark.parametrize("message", ["Delhi", "the second one", "Add both", "yes"])
def test_answers(message):
    assert pending_answer(ChatState("c", pending=PENDING), message) == PENDING


@pytest.mark.parametrize("message", ["who is John?", "make a csv of vendors", "list all files", "cancel", "never mind", ""])
def test_not_answers(message):
    assert pending_answer(ChatState("c", pending=PENDING), message) is None


def test_only_a_question_can_be_answered(monkeypatch):
    assert pending_answer(ChatState("c"), "Delhi") is None
    assert pending_answer(ChatState("c", pending={"kind": "plan"}), "Delhi") is None
    monkeypatch.setattr(runner, "scope_from_answer", lambda a: {"all": True} if a == "All documents" else None)
    waiting = ChatState("c", pending={"kind": "scope", "request": "x", "choices": ["All documents"]})
    assert pending_answer(waiting, "All documents")["kind"] == "scope"
    assert pending_answer(waiting, "a poem please") is None


# ---------- running ----------


def test_a_finished_task(world):
    events = list(stream(world))
    run, context = world.runs[0]
    assert run.request == "make a excel of John" and "Earlier: payroll" in context
    assert not run.confirmed and not run.asked and not run.has_edit_files
    assert [e["event"] for e in events] == ["step", "meta", "token", "extra"] and text(events) == "ok"
    assert world.required == 1


def test_the_fallback_takes_over(world):
    world.outcomes = [Outcome("failed", "no tools")]
    assert text(list(stream(world))) == "planned" and world.fell_back == 1


def test_publishing_records_the_file(world):
    def make(run):
        path = world.tmp / "People.xlsx"
        path.write_bytes(b"x")
        data = run.publish(Built(path, "xlsx", "note", "6 documents", 3))
        run.files.append(data)
        run.last_task = {"tool": "build_spreadsheet", "args": {"subject": "John"}}
        assert data == {
            "id": 34, "name": "People.xlsx", "fmt": "xlsx", "size_bytes": 1, "source": "6 documents",
            "download_path": "/history/exports/34/download",
        }  # fmt: skip
        return Outcome("done", "made")

    world.outcomes = [make]
    list(stream(world))
    assert world.exports[0]["fmt"] == "xlsx" and world.exports[0]["source_name"] == "6 documents"
    assert {"last_task": {"tool": "build_spreadsheet", "args": {"subject": "John"}, "id": 34, "name": "People.xlsx"}} in world.saved


LAST = {"tool": "build_spreadsheet", "args": {"columns": ["Role"]}, "id": 34, "name": "People.xlsx"}


def test_a_follow_up_sees_the_last_task(world):
    world.state.last_task = LAST
    world.export_rows[34] = SimpleNamespace(query_history_id=9)
    list(stream(world, "add the phone number"))
    context = world.runs[0][1]
    assert "g34" in context and "People.xlsx" in context and json.dumps(LAST["args"]) in context


@pytest.mark.parametrize("row,before", [(None, None), (SimpleNamespace(query_history_id=None), None), (SimpleNamespace(query_history_id=9), 9)])
def test_a_task_that_was_deleted_or_is_being_redone_is_not_seen(world, row, before):
    world.state.last_task = LAST
    world.export_rows[34] = row
    list(stream(world, "add the phone number", before_history_id=before))
    assert "g34" not in world.runs[0][1]


# ---------- nothing selected ----------


def test_nothing_selected_asks_which_documents_without_the_model(world):
    events = list(stream(world, chat_only=True))
    assert events_of(events, "route")[0]["action"] == "task_question"
    assert events_of(events, "choices") == [{"question": "Which documents should I use?", "choices": ["All documents", "HR"]}]
    assert text(events) == "Which documents should I use?"
    assert world.state.pending == {"kind": "scope", "request": "make a excel of John", "choices": ["All documents", "HR"]}
    assert world.loops == 0 and world.required == 0


def test_choosing_the_documents_resumes_the_request_and_is_kept(world):
    pending = {"kind": "scope", "request": "make a excel of John", "choices": ["All documents", "HR"]}
    world.state.pending = pending
    list(stream(world, "HR", pending=pending, chat_only=True))
    run = world.runs[0][0]
    assert run.request == "make a excel of John" and run.scope.folders == ("HR",)
    assert world.state.scope == {"folders": ["HR"]} and world.state.pending is None
    list(stream(world, "add the phone number", chat_only=True))
    assert world.runs[1][0].scope.folders == ("HR",)


# ---------- questions and plans ----------


def test_a_question_waits_and_its_answer_resumes(world):
    world.outcomes = [Outcome("question", "Which John?", {"question": "Which John?", "choices": ["Pune", "Delhi"]})]
    events = list(stream(world))
    assert events_of(events, "route")[0]["action"] == "task_question"
    assert events_of(events, "choices")[0]["choices"] == ["Pune", "Delhi"]
    pending = world.state.pending
    assert pending == {"kind": "question", "request": "make a excel of John", "question": "Which John?", "choices": ["Pune", "Delhi"]}
    world.outcomes = [Outcome("done", "ok")]
    list(stream(world, "Pune", pending=pending))
    run, context = world.runs[-1]
    assert run.request == "make a excel of John" and run.asked and run.answer == "Pune"
    assert "Which John?" in context and "Pune" in context and world.state.pending is None


def test_a_file_made_before_the_question_is_still_reported(world):
    def ask(run):
        run.notes.append("I built a.xlsx")
        return Outcome("question", "And b?", {"question": "And b?", "choices": []})

    world.outcomes = [ask]
    assert text(list(stream(world))) == "I built a.xlsx\n\nAnd b?"


def test_a_plan_is_confirmed_and_built_with_exactly_its_arguments(world, monkeypatch):
    args = {"columns": [{"name": "Role"}], "subject": "John"}
    world.outcomes = [Outcome("plan", "This reads 30 documents", {"tool": "build_spreadsheet", "args": args})]
    events = list(stream(world))
    assert events_of(events, "route")[0]["action"] == "task_plan" and text(events) == "This reads 30 documents"

    seen = []

    def run_tool(run, name, tool_args):
        seen.append((name, tool_args, run.confirmed))
        run.notes.append("built")
        run.files.append({"id": 1, "name": "a.xlsx"})
        yield {"event": "file", "data": {"id": 1}}
        return tools.ToolResult("Made")

    monkeypatch.setattr(runner, "run_tool", run_tool)
    events = list(stream(world, confirm_task=True))
    assert seen == [("build_spreadsheet", args, True)] and text(events) == "built" and world.loops == 1
    assert world.state.pending is None
    assert [s["state"] for s in events_of(events, "step")] == ["running", "done"]


def test_confirming_without_a_waiting_plan_runs_the_agent_confirmed(world):
    list(stream(world, confirm_task=True))
    assert world.runs[0][0].confirmed
    world.state.pending = {"kind": "plan", "turn": "another request", "request": "y", "tool": "build_spreadsheet", "args": {}}
    list(stream(world, confirm_task=True))
    assert world.loops == 2


def test_a_confirmed_plan_that_fails_says_why(world, monkeypatch):
    world.state.pending = {"kind": "plan", "turn": "make a excel of John", "request": "y", "tool": "build_spreadsheet", "args": {}}

    def run_tool(run, name, args):
        if False:
            yield
        return tools.ToolResult("Error: No document mentions John.", failed=True)

    monkeypatch.setattr(runner, "run_tool", run_tool)
    assert text(list(stream(world, confirm_task=True))) == "I couldn't make that file. No document mentions John."


def test_a_stored_plan_can_only_name_a_building_tool(world):
    world.state.pending = {"kind": "plan", "turn": "make a excel of John", "request": "y", "tool": "ask_user", "args": {}}
    list(stream(world, confirm_task=True))
    assert world.loops == 1


# ---------- handing over ----------


def test_an_edit_is_handed_over(world, monkeypatch):
    import sys

    fake = SimpleNamespace(edit_events=lambda session, **kw: iter([{"event": "token", "data": {"text": f"edited {kw['file_ids']} {kw['instruction']}"}}]))
    monkeypatch.setitem(sys.modules, "app.editing.service", fake)
    world.outcomes = [Outcome("handover", data={"kind": "edit", "instruction": "fix it"})]
    events = list(stream(world, "fix it", file_ids=[7]))
    assert world.runs[0][0].has_edit_files
    assert events_of(events, "route")[0]["action"] == "edit" and text(events) == "edited [7] fix it"


def test_a_report_is_handed_over_with_its_recorded_turn(world, monkeypatch):
    seen = {}

    def report_stream(session, payload):
        seen.update(question=payload.question, folders=payload.folders, chat_only=payload.chat_only)
        yield {"event": "recorded", "data": {"history_id": 5}}

    monkeypatch.setattr(runner, "report_stream", report_stream)
    world.state.scope = {"folders": ["HR"]}
    world.outcomes = [Outcome("handover", data={"kind": "report", "instruction": "x"})]
    events = list(stream(world, "make a report", chat_only=True))
    assert events_of(events, "route")[0]["action"] == "report" and events_of(events, "recorded")
    assert seen == {"question": "make a report", "folders": ["HR"], "chat_only": False}


def test_a_question_found_by_the_planner_is_searched(world):
    world.outcomes = [Outcome("failed")]
    world.fallbacks = [Outcome("answer", data={"question": "What did John earn?"})]
    events = list(stream(world, folders=["hr"]))
    assert world.searches == [("What did John earn?", ("hr",))] and events_of(events, "route")[0]["action"] == "search"


# ---------- stopping ----------


def test_stopping_mid_build_records_nothing(world, monkeypatch):
    reads = []

    def build(session, scope, llm, *, out_dir, **kw):
        out_dir.mkdir(parents=True)
        (out_dir / "half.xlsx").write_bytes(b"x")
        for i in range(5):
            reads.append(i)
            yield {"event": "status", "data": {"text": f"Reading {i}"}}

    def loop(run, context):
        result = yield from tools.run_tool(run, "build_spreadsheet", {"request": "x", "columns": ["A"], "one_row_per": "item"})
        return Outcome("done", result.text)

    monkeypatch.setattr(tools, "build_spreadsheet", build)
    monkeypatch.setattr(runner, "run_loop", loop)
    generator = stream(world)
    next(generator)
    next(generator)
    generator.close()
    assert reads == [0, 1] and world.exports == []
    assert not [p for p in (Path(settings.data_dir) / "outputs").rglob("*") if p.is_file()]


def test_a_task_that_breaks_can_be_answered_again(world):
    import httpx

    pending = {"kind": "scope", "request": "make a excel of John", "choices": ["HR"]}
    world.state.pending = pending

    def broken(run):
        raise httpx.ConnectError("down")

    world.outcomes = [broken]
    with pytest.raises(httpx.ConnectError):
        list(stream(world, "HR", pending=pending, chat_only=True))
    assert world.state.pending == pending
    world.outcomes = [Outcome("done", "ok")]
    list(stream(world, "HR", pending=pending, chat_only=True))
    assert world.state.pending is None


# ---------- found in review ----------


def test_a_phrase_nothing_is_found_for_is_not_blamed_on_the_wording(world):
    from app.agent.fallback import CANT_WORK_OUT_MESSAGE
    from app.search.ask import NOT_FOUND_MESSAGE

    world.outcomes, world.fallbacks = [Outcome("failed")], [Outcome("done", CANT_WORK_OUT_MESSAGE)]
    assert text(list(stream(world, "Seller name"))) == NOT_FOUND_MESSAGE
    assert text(list(stream(world, "make a excel of John"))) == CANT_WORK_OUT_MESSAGE


def test_an_answered_turn_remembers_what_it_resumed(world):
    pending = {"kind": "question", "request": "make a excel of John", "question": "Which John?", "choices": ["Pune"]}
    events = list(stream(world, "Pune", pending=pending))
    assert events_of(events, "task") == [pending]
    assert not events_of(list(stream(world, "make a excel of John")), "task")


def test_a_plan_reached_by_an_answer_remembers_it_too(world, monkeypatch):
    pending = {"kind": "question", "request": "make a excel of John", "question": "Which John?", "choices": ["Pune"]}
    world.outcomes = [Outcome("plan", "30 documents", {"tool": "build_spreadsheet", "args": {}})]
    list(stream(world, "Pune", pending=pending))
    assert world.state.pending["origin"] == pending

    def run_tool(run, name, args):
        if False:
            yield
        return tools.ToolResult("Made")

    monkeypatch.setattr(runner, "run_tool", run_tool)
    assert events_of(list(stream(world, "Pune", confirm_task=True)), "task") == [pending]


def test_regenerating_hides_files_made_later(world):
    list(stream(world, before_history_id=9))
    assert world.runs[0][0].scope.before_id == 9


def test_a_report_after_an_answer_says_what_was_answered(world, monkeypatch):
    seen = {}

    def report_stream(session, payload):
        seen["question"] = payload.question
        yield {"event": "token", "data": {"text": "r"}}

    monkeypatch.setattr(runner, "report_stream", report_stream)
    pending = {"kind": "question", "request": "make a report", "question": "On whom?", "choices": []}
    world.outcomes = [Outcome("handover", data={"kind": "report", "instruction": "x"})]
    list(stream(world, "Asha", pending=pending, folders=["hr"]))
    assert seen["question"] == "make a report\n(Asha)"
