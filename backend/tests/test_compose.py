"""Merging and section-by-section writing: nothing is skipped, and what could not be done is listed."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.agent.tools as tools
from app.agent.compose import (
    Source,
    converted_text,
    merged_markdown,
    missing_numbers,
    safe_markdown,
    sections_text,
    split_parts,
    write_file,
    written_markdown,
)
from app.agent.scope import AgentScope
from app.agent.tools import AgentRun, run_tool
from app.search.report import ReportDocument, ReportLimits
from app.summarization.chunker import chunk_markdown

LIMITS = ReportLimits(batch_chars=5000, max_files=50, max_chars=1_000_000, notes_chars=40_000, parallel=1)


def drain(generator):
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            return stop.value, events


def test_splitting_loses_no_word():
    text = "\n\n".join(f"Paragraph {n} " + "word " * 80 for n in range(60)) + "\n\n" + "x" * 15000
    parts = split_parts(text, 2000)
    assert all(len(p) <= 2000 for p in parts)
    assert "".join("".join(p.split()) for p in parts) == "".join(text.split())


def test_text_above_the_first_heading_is_chunked_too():
    chunks = chunk_markdown("Invoice 42 for Acme\n\n## Lines\n\nPens")
    assert [c.text for c in chunks] == ["Invoice 42 for Acme", "Pens"]


def test_a_converted_file_that_belongs_to_another_document_is_not_used(tmp_path):
    raw, converted = tmp_path / "raw", tmp_path / "converted"
    converted.mkdir()
    (converted / "report.md").write_text("from the pdf", encoding="utf-8")
    (converted / "report.md.json").write_text(json.dumps({"source_path": str(raw / "report.pdf")}), encoding="utf-8")
    assert converted_text(str(raw / "report.pdf"), str(raw), converted) == "from the pdf"
    assert converted_text(str(raw / "report.docx"), str(raw), converted) is None


def test_a_split_section_gets_its_heading_once():
    assert sections_text([("(untitled)", "top"), ("A", "one"), ("A", "two")]) == "top\n\n## A\n\none\n\ntwo"


def test_document_text_cannot_fetch_pictures_or_swallow_what_follows():
    text = safe_markdown("# Title\n![secret](file:///etc/passwd)\n```\ncode", shift=2)
    assert "![" not in text
    assert text.startswith("### Title")
    assert text.endswith("```")


def test_text_in_angle_brackets_is_kept():
    text = safe_markdown("Use <Name> here, `<code>` too <!-- image -->")
    assert text == "Use &lt;Name> here, `<code>` too [image]"


def test_merge_keeps_every_word_and_lists_coverage():
    markdown = merged_markdown("All", [Source("a.txt", "Alpha 1"), Source("b.txt", "Beta 2")], ["c.pdf"])
    assert "Alpha 1" in markdown and "Beta 2" in markdown
    assert "2 of 3 files" in markdown and "- c.pdf" in markdown


def test_pandoc_reads_merged_files_without_raw_html_or_metadata(tmp_path):
    commands = []
    write_file("# x", tmp_path, "x", "docx", "Calibri", "1F4E79", runner=lambda cmd: commands.append(cmd) or 0)
    assert "gfm-raw_html-yaml_metadata_block-tex_math_dollars" in commands[0]


def test_numbers_left_out_are_found():
    assert missing_numbers("Paid 1,200 on 3 May, ref 7781, clause 12", "Paid 1200 on 3 May") == ["7781"]


class Writer:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def chat(self, system, user, **kwargs):
        self.seen.append(user)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_every_part_is_written_and_a_failed_part_keeps_its_original_text():
    llm = Writer(["Sales were 400.", RuntimeError("busy"), RuntimeError("busy"), "NONE"])
    sources = [Source("a.txt", "Sales 400, price 925"), Source("b.txt", "Original B 55"), Source("c.txt", "Menu")]
    (markdown, parts, failed, _), events = drain(written_markdown("R", "sales", sources, [], llm))
    assert (parts, failed) == (3, 1)
    assert len(events) == 3
    assert "Sales were 400." in markdown
    assert "Original B 55" in markdown
    assert "numbers in the source that are not in the section: 925" in markdown
    assert "c.txt: read, nothing relevant" in markdown


# ---------- the tools ----------


def make_run(tmp_path, monkeypatch, files, llm=None, file_ids=()):
    documents = [ReportDocument(path, [("", text)], i) for i, path, text in files if text]
    monkeypatch.setattr(tools, "scope_files", lambda session, scope, refs: [(i, p) for i, p, _ in files])
    monkeypatch.setattr(tools, "load_documents", lambda session, scope, ids: documents)

    def fake_write(markdown, out_dir, stem, fmt, font, accent):
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{stem}.{fmt}"
        path.write_text(markdown, encoding="utf-8")
        return path

    monkeypatch.setattr(tools, "write_file", fake_write)
    made = []
    run = AgentRun(
        session=SimpleNamespace(rollback=lambda: None),
        scope=AgentScope("/raw", (), file_ids, None, None, "c"),
        llm=llm,
        search=lambda query, k, ids: [],
        limits=LIMITS,
        request="merge these",
        has_edit_files=False,
        confirmed=False,
        out_root=tmp_path / "outputs",
        publish=lambda built: made.append(built) or {"id": 1, "name": built.path.name, "fmt": built.fmt},
    )
    return run, made


def test_merge_tool_includes_every_readable_file_and_names_the_rest(tmp_path, monkeypatch):
    files = [(1, "/raw/a.txt", "Alpha"), (2, "/raw/b.txt", "Beta"), (3, "/raw/c.pdf", "")]
    run, made = make_run(tmp_path, monkeypatch, files)
    result, _ = drain(run_tool(run, "merge_files", {"title": "All", "format": "docx"}))
    assert not result.failed
    text = made[0].path.read_text(encoding="utf-8")
    assert "Alpha" in text and "Beta" in text
    assert "Merged 2 of 3 files" in made[0].note and "c.pdf" in made[0].note


def test_merge_with_nothing_selected_asks_for_files(tmp_path, monkeypatch):
    run, made = make_run(tmp_path, monkeypatch, [])
    result, _ = drain(run_tool(run, "merge_files", {"title": "All", "format": "docx"}))
    assert result.failed and "No documents are selected" in result.text and not made


def test_writing_from_many_files_shows_a_plan_first(tmp_path, monkeypatch):
    files = [(i, f"/raw/{i}.txt", "text") for i in range(1, 30)]
    run, made = make_run(tmp_path, monkeypatch, files, llm=Writer([]))
    result, _ = drain(run_tool(run, "write_from_files", {"title": "R", "format": "pdf", "request": "all"}))
    assert result.ends == "plan" and result.data["tool"] == "write_from_files" and not made


def test_writing_from_files_reads_each_one(tmp_path, monkeypatch):
    llm = Writer(["About one.", "About two."])
    run, made = make_run(tmp_path, monkeypatch, [(1, "/raw/1.txt", "one"), (2, "/raw/2.txt", "two")], llm=llm)
    result, _ = drain(run_tool(run, "write_from_files", {"title": "R", "format": "docx", "request": "all"}))
    assert not result.failed and len(llm.seen) == 2
    assert "Read 2 of 2 files" in made[0].note


def test_a_report_on_the_files_cannot_be_written_from_a_glance(tmp_path, monkeypatch):
    run, made = make_run(tmp_path, monkeypatch, [(1, "/raw/1.txt", "one")])
    run.request = "Make a Word report on all these files"
    args = {"format": "docx", "title": "R", "blocks": [{"type": "paragraph", "text": "short"}]}
    result, _ = drain(run_tool(run, "make_document", args))
    assert result.failed and "write_from_files" in result.text and not made


def test_a_document_is_written_from_the_message_without_any_documents(tmp_path, monkeypatch):
    from app.agent.tools import write_from_message

    llm = Writer(["```markdown\n# Packs\n\nUltra is the largest. Use <Name>.\n```"])
    run, made = make_run(tmp_path, monkeypatch, [], llm=llm, file_ids=(0,))
    run.request = "make a file for me: " + "Ultra is the largest pack. " * 20
    result, _ = drain(write_from_message(run))
    assert not result.failed and made[0].path.name == "Packs.docx"
    assert "Ultra is the largest." in made[0].path.read_text(encoding="utf-8")


def test_only_a_file_request_with_nothing_to_read_is_written_from_the_message():
    from app.agent.runner import _must_write_from_message

    payload = SimpleNamespace(mode="document")
    run = SimpleNamespace(scope=SimpleNamespace(file_ids=(0,)), files=[], previous="", request="make a file: " + "text " * 90)
    assert _must_write_from_message(payload, run, SimpleNamespace(kind="answer"))
    assert not _must_write_from_message(payload, run, SimpleNamespace(kind="question"))
    run.scope.file_ids = (3,)
    assert not _must_write_from_message(payload, run, SimpleNamespace(kind="answer"))


def test_a_report_file_on_the_documents_is_written_even_if_the_model_asks_for_a_chat_report(tmp_path, monkeypatch):
    run, made = make_run(tmp_path, monkeypatch, [(1, "/raw/1.txt", "one")], llm=Writer(["About one."]))
    run.request = "Make a Word report on all these files"
    result, _ = drain(run_tool(run, "run_workflow", {"kind": "report", "instruction": "x"}))
    assert not result.failed and result.ends is None and made[0].fmt == "docx"


def test_changing_a_made_document_applies_only_the_named_lines(tmp_path, monkeypatch):
    from app.agent.tools import write_from_message

    llm = Writer([json.dumps({"operations": [{"op": "add_after", "line": 4, "text": "order desks"}]})])
    run, made = make_run(tmp_path, monkeypatch, [], llm=llm, file_ids=(0,))
    run.request = "Add a bullet: order desks"
    run.previous = chr(10).join(["# Plan", "", "- buy chairs", "- paint office"])
    run.previous_format = "docx"
    result, _ = drain(write_from_message(run))
    assert not result.failed
    text = made[0].path.read_text(encoding="utf-8")
    assert text.split(chr(10)) == ["# Plan", "", "- buy chairs", "- paint office", "- order desks"]
    assert "added" in made[0].note


def test_a_change_the_model_cannot_name_makes_no_file(tmp_path, monkeypatch):
    from app.agent.tools import write_from_message

    run, made = make_run(tmp_path, monkeypatch, [], llm=Writer(['{"operations": []}']), file_ids=(0,))
    run.previous = "# Plan"
    result, _ = drain(write_from_message(run))
    assert result.failed and not made


def test_a_list_packed_into_one_paragraph_becomes_bullets():
    from app.export.document_builder import parse_spec

    spec = parse_spec({"format": "docx", "title": "Plan", "blocks": [{"type": "paragraph", "text": "Plan" + chr(10) + chr(10) + "- a" + chr(10) + "- b"}]})
    assert [b.kind for b in spec.blocks] == ["bullets"] and spec.blocks[0].items == ("a", "b")


def test_the_text_of_a_made_document_is_kept_from_either_kind_of_arguments():
    from app.agent.tools import made_text

    assert made_text({"text": "# A"}) == "# A"
    args = {"format": "docx", "title": "T", "blocks": [{"type": "bullets", "items": ["one"]}]}
    assert "- one" in made_text(args)


@pytest.mark.parametrize(
    "request_text, expected",
    [
        ("Add a bullet: order desks. Make the Word document again.", ["# Plan", "", "- buy chairs", "- paint office", "- order desks"]),
        ("Remove the bullet paint office", ["# Plan", "", "- buy chairs"]),
        ("Change buy chairs to buy 12 chairs", ["# Plan", "", "- buy 12 chairs", "- paint office"]),
    ],
)
def test_plain_changes_need_no_model(request_text, expected):
    from app.agent.compose import change_markdown

    text, done = change_markdown(None, chr(10).join(["# Plan", "", "- buy chairs", "- paint office"]), request_text)
    assert text.split(chr(10)) == expected and done


def test_a_new_document_is_not_taken_for_a_change():
    from app.agent.runner import carries_new_document

    assert carries_new_document("Make a Word document titled Plan with two bullets")
    assert not carries_new_document("Add a bullet: order desks. Make the Word document again.")
    assert not carries_new_document("Make the title bold")


def test_a_section_that_repeats_the_title_loses_that_heading():
    llm = Writer(["### Employee Pay Report" + chr(10) + chr(10) + "| Name | Pay |" + chr(10) + "|---|---|" + chr(10) + "| Asha | 52000 |"])
    (markdown, _, _, _), _ = drain(written_markdown("Employee Pay Report", "pay", [Source("a.md", "Asha 52000")], [], llm))
    assert markdown.count("Employee Pay Report") == 1 and "| Asha | 52000 |" in markdown


def test_a_heading_repeated_by_later_parts_of_a_file_is_given_once():
    part = "## Invoice Amounts" + chr(10) + chr(10) + "| Phase | Amount |"
    llm = Writer([part + chr(10) + "| 1 | 1037 |", part + chr(10) + "| 2 | 2037 |"])
    long = "a " * 5000
    (markdown, parts, _, _), _ = drain(written_markdown("Contract", "amounts", [Source("c.md", long)], [], llm))
    assert parts == 2 and markdown.count("Invoice Amounts") == 1
    assert "| 1 | 1037 |" in markdown and "| 2 | 2037 |" in markdown


@pytest.mark.parametrize(
    "request_text, title",
    [
        ("Make a Word report on this file listing the invoice amount for every phase", "The invoice amount for every phase"),
        ("Make a Word report on all these files about each employee's pay", "Each employee's pay"),
        ("Make a PDF report on these files", "Report"),
    ],
)
def test_a_report_title_comes_from_the_request(request_text, title):
    from app.agent.tools import title_from_request

    assert title_from_request(request_text) == title


def test_notes_to_check_are_listed_in_the_reply(tmp_path, monkeypatch):
    llm = Writer(["The total is given."])
    run, made = make_run(tmp_path, monkeypatch, [(1, "/raw/1.txt", "Total 4821")], llm=llm)
    result, _ = drain(run_tool(run, "write_from_files", {"title": "R", "format": "docx", "request": "all"}))
    assert "**To check:**" in made[0].note and "1.txt" in made[0].note


def test_an_answer_saved_as_a_file_takes_the_question_as_title():
    from app.agent.runner import answer_markdown

    title, markdown = answer_markdown("What is the difference between the packs?", "Ultra needs 32 GB [1].", ["/raw/packs.md"])
    assert title == "What is the difference between the packs"
    assert "Ultra needs 32 GB." in markdown and "[1]" not in markdown
    assert markdown.rstrip().endswith("- packs.md")


def test_a_report_with_its_own_title_keeps_it_and_loses_the_marks():
    from app.agent.runner import answer_markdown

    title, markdown = answer_markdown("make a guide", "# Quick Start" + chr(10) + chr(10) + "Docent searches files [1][2]. See [link](http://x) [1, 2].")
    assert title == "Quick Start" and markdown.count("# Quick Start") == 1
    assert "Docent searches files. See [link](http://x)." in markdown


@pytest.mark.parametrize("grounded, made", [(True, 1), (False, 0)])
def test_only_something_written_from_documents_becomes_a_file(tmp_path, monkeypatch, grounded, made):
    import app.agent.runner as runner

    saved = []
    monkeypatch.setattr(runner, "_answer_as_file", lambda *a: saved.append(a) or iter(()))
    events = [{"event": "meta", "data": {"sources": ["a.md"], "grounded": grounded}}, {"event": "token", "data": {"text": "x"}}]
    assert list(runner._with_file(None, "c", None, "q", iter(events))) == events
    assert len(saved) == made



@pytest.mark.parametrize("named, suffix", [("xlsx", ".xlsx"), ("csv", ".csv"), ("pdf", ".pdf"), (None, ".docx")])
def test_a_written_document_is_saved_in_the_format_asked_for(tmp_path, monkeypatch, named, suffix):
    import app.agent.tools as tools_module

    monkeypatch.setattr(tools_module, "write_file", lambda md, out, stem, fmt, font, accent: out / f"{stem}.{fmt}")
    markdown = "# Budget" + chr(10) + chr(10) + "| Item | Cost |" + chr(10) + "|---|---|" + chr(10) + "| Pens | 120 |"
    fmt, path = tools_module.save_markdown(markdown, tmp_path, "Budget", named)
    assert path.suffix == suffix and fmt == suffix[1:]


def test_a_spreadsheet_without_a_table_falls_back_to_word(tmp_path, monkeypatch):
    import app.agent.tools as tools_module

    monkeypatch.setattr(tools_module, "write_file", lambda md, out, stem, fmt, font, accent: out / f"{stem}.{fmt}")
    fmt, path = tools_module.save_markdown("# Notes" + chr(10) + chr(10) + "No table here.", tmp_path, "Notes", "xlsx")
    assert fmt == "docx"
