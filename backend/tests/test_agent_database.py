"""The agent's own SQL, and a whole request through it, on a live Postgres (rolled back). Only the model is faked."""

import json
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

import app.agent.runner as runner
import app.agent.tools as tools
import app.tasks.correlate as correlate
from app.agent.excel import pick_documents, scope_files
from app.agent.scope import AgentScope
from app.agent.types import ToolProblem
from app.config import settings
from app.conversation.state import load_state
from app.history.store import link_exports, record_query
from app.main import QuestionRequest
from app.models import ChunkRecord, FileRecord
from app.search.report import ReportLimits
from tests.test_agent_scope import session  # noqa: F401  (fixture)

RAW = "/zz_agent_db/raw"
LIMITS = ReportLimits(5000, 50, 10**6, 1, 1)
SCOPE = AgentScope(RAW, ("hr",), (), None, None, "zz-agent-db")
TEXTS = {
    "hr/may.md": "John Smith was paid 1,20,000 on 3 May 2024.",
    "hr/other.md": "Nothing to see.",
    "hrX/secret.md": "John Smith SECRET was paid 9.",
    "uploads/chat.md": "John Smith UPLOAD was paid 8.",
}


@pytest.fixture
def library(session):  # noqa: F811
    ids = {}
    for name, text in TEXTS.items():
        record = FileRecord(path=f"{RAW}/{name}", sha256=name, mime_type="text/markdown", size_bytes=1, queue="convert_fast", status="converted")
        session.add(record)
        session.flush()
        session.add(ChunkRecord(file_id=record.id, text=text, heading="", chunk_index=0, embedding=[1.0] + [0.0] * 1023))
        ids[name] = record.id
    session.flush()
    return ids


def test_listing_and_lookups_stay_inside_the_scope(session, library):  # noqa: F811
    rows, total = tools.list_rows(session, SCOPE, "", 10)
    assert (sorted(r.path for r in rows), total) == ([f"{RAW}/hr/may.md", f"{RAW}/hr/other.md"], 2)
    assert tools.list_rows(session, SCOPE, "MAY", 10)[1] == 1 and tools.list_rows(session, SCOPE, "m_y", 10)[1] == 0
    paths = [f"{RAW}/{n}" for n in TEXTS]
    assert tools.ids_by_path(session, SCOPE, paths) == {f"{RAW}/hr/{n}.md": library[f"hr/{n}.md"] for n in ("may", "other")}
    assert [i for i, _ in scope_files(session, SCOPE, None)] == [library["hr/may.md"], library["hr/other.md"]]
    assert tools.made_rows(session, SCOPE) == []


def test_a_subject_is_found_only_inside_the_scope(session, library):  # noqa: F811
    picked = pick_documents(session, SCOPE, None, "John Smith", LIMITS)
    assert [d.name for d in picked.documents] == ["may.md"] and picked.in_scope == 2
    with pytest.raises(ToolProblem):
        pick_documents(session, SCOPE, None, "Zed", LIMITS)


class Model:
    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def chat_tools(self, messages, tools, **kwargs):
        self.prompts.append(json.dumps(messages))
        name, args = self.replies.pop(0) if self.replies else (None, None)
        if name is None:
            return {"content": "done", "tool_calls": []}
        return {"content": "", "tool_calls": [{"id": "c", "name": name, "arguments": json.dumps(args)}]}

    def chat(self, system, user, temperature=0.2, **kwargs):
        self.prompts.append(user)
        return json.dumps({"rows": [{"Name": "John Smith", "Amount": "120000"}] if "1,20,000" in user else []})


def test_a_whole_request(session, library, tmp_path, monkeypatch):  # noqa: F811
    build = {"request": "pay", "columns": ["Name", {"name": "Amount", "kind": "number"}], "one_row_per": "item", "subject": "John Smith", "sheet": "John"}
    model = Model(("list_files", {}), ("find_subject", {"name": "John Smith"}), ("read_file", {"ref": f"f{library['hrX/secret.md']}"}), ("build_spreadsheet", build))
    monkeypatch.setattr(correlate, "_text_llm", model)
    monkeypatch.setattr(correlate, "_raw_dir", RAW)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    payload = QuestionRequest(question="make a excel of John Smith", folders=["hr"], conversation_id="zz-agent-db")

    events = list(runner.agent_stream(session, payload, question=payload.question))
    [file] = [e["data"] for e in events if e["event"] == "file"]
    path = next((tmp_path / "outputs").rglob("John.xlsx"))
    assert [list(r) for r in load_workbook(path).active.iter_rows(values_only=True)] == [["Source", "Name", "Amount"], ["may.md", "John Smith", 120000]]
    assert "SECRET" not in " ".join(model.prompts) and "UPLOAD" not in " ".join(model.prompts)

    turn = record_query(session, question=payload.question, result={"answer": "made"}, conversation_id="zz-agent-db")
    link_exports(session, [file["id"]], turn)
    assert load_state(session, "zz-agent-db").last_task["id"] == file["id"]
    assert tools.made_rows(session, SCOPE) == [(file["id"], "John.xlsx")]

    # "as csv": the file made before is exported again, and the model is told what it was made with
    again = Model(("export_tables", {"ref": f"g{file['id']}", "format": "csv"}))
    monkeypatch.setattr(correlate, "_text_llm", again)
    follow = SimpleNamespace(**{**payload.model_dump(), "question": "now as csv"})
    events = list(runner.agent_stream(session, follow, question="now as csv"))
    assert [e["data"]["name"] for e in events if e["event"] == "file"] == ["John.csv"]
    assert f"g{file['id']}" in again.prompts[0] and "make a excel of John Smith" in again.prompts[0]
