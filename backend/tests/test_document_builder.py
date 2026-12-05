"""New Word, PDF and Excel files from a spec: what is refused, and what is written."""

from types import SimpleNamespace

import pytest
from docx import Document
from openpyxl import load_workbook

from app.agent.tools import AgentRun, run_tool
from app.agent.scope import AgentScope
from app.export.document_builder import DEFAULT_ACCENT, MAX_BLOCKS, _markdown, describe, parse_spec, render


def spec_args(**overrides):
    args = {
        "format": "docx",
        "title": "Offer letter",
        "style": {"font": "Georgia", "accent": "#1F4E79", "body_size": 12},
        "blocks": [
            {"type": "heading", "text": "Terms", "level": 1},
            {"type": "paragraph", "text": "Dear Sam, we are pleased to offer you the role."},
            {"type": "bullets", "items": ["Start 1 June", "Salary 50,000"]},
            {"type": "numbered", "items": ["Sign", "Return"]},
            {"type": "table", "caption": "Pay", "headers": ["Item", "Amount"], "rows": [["Base", 50000], ["Bonus", "=1+1"]]},
            {"type": "page_break"},
            {"type": "paragraph", "text": "Regards"},
        ],
    }
    args.update(overrides)
    return args


def test_parse_keeps_valid_style_and_blocks():
    spec = parse_spec(spec_args())
    assert spec.font == "Georgia"
    assert spec.accent == "1F4E79"
    assert spec.body_size == 12
    assert [b.kind for b in spec.blocks] == ["heading", "paragraph", "bullets", "numbered", "table", "page_break", "paragraph"]


def test_unknown_font_and_bad_colour_fall_back_to_defaults():
    spec = parse_spec(spec_args(style={"font": "Comic Sans", "accent": "blue", "body_size": 40}))
    assert spec.font == "Calibri"
    assert spec.accent == DEFAULT_ACCENT
    assert spec.body_size == 11


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"format": "rtf"}, "'format' must be one of"),
        ({"title": "  "}, "'title' is empty"),
        ({"blocks": []}, "non-empty list"),
        ({"blocks": [{"type": "image"}]}, "has type 'image'"),
        ({"blocks": [{"type": "heading", "text": "x", "level": 4}]}, "level is 1, 2 or 3"),
        ({"blocks": [{"type": "table", "headers": ["a", "b"], "rows": [["only one"]]}]}, "exactly 2 cells"),
        ({"blocks": [{"type": "table", "headers": []}]}, "column names"),
        ({"blocks": [{"type": "paragraph", "text": True}]}, "must be text"),
        ({"blocks": [{"type": "paragraph", "text": "x"}] * (MAX_BLOCKS + 1)}, "At most"),
        ({"format": "xlsx", "blocks": [{"type": "paragraph", "text": "x"}]}, "holds tables"),
    ],
)
def test_bad_specs_are_refused_with_a_reason(overrides, message):
    with pytest.raises(ValueError, match=message):
        parse_spec(spec_args(**overrides))


def test_too_many_table_rows_in_all_are_refused():
    rows = [["x"]] * 600
    blocks = [{"type": "table", "headers": ["a"], "rows": rows}, {"type": "table", "headers": ["a"], "rows": rows}]
    with pytest.raises(ValueError, match="more than"):
        parse_spec(spec_args(blocks=blocks))


def test_docx_has_the_chosen_font_heading_colour_and_shaded_header(tmp_path):
    path = render(parse_spec(spec_args()), tmp_path, "offer")
    document = Document(path)
    assert document.styles["Normal"].font.name == "Georgia"
    assert str(document.styles["Heading 1"].font.color.rgb) == "1F4E79"
    assert document.paragraphs[0].text == "Offer letter"
    table = document.tables[0]
    assert [c.text for c in table.rows[0].cells] == ["Item", "Amount"]
    assert table.rows[0].cells[0]._tc.xml.count('w:fill="1F4E79"') == 1
    assert table.rows[1].cells[1].text == "50000"


def test_xlsx_keeps_text_from_documents_as_text(tmp_path):
    args = spec_args(format="xlsx")
    path = render(parse_spec(args), tmp_path, "pay")
    sheet = load_workbook(path).worksheets[0]
    assert sheet["A1"].value == "Item"
    assert sheet["B2"].value == 50000
    assert sheet["B3"].value == "=1+1"
    assert sheet["B3"].data_type == "s"  # written as text, not a live formula


def test_pdf_route_writes_markdown_for_the_docent_template(tmp_path):
    spec = parse_spec(spec_args(format="pdf"))
    text = _markdown(spec)
    assert text.startswith("# Offer letter")
    assert "## Terms" in text
    assert "- Start 1 June" in text
    assert "1. Sign" in text
    assert "| Item | Amount |" in text
    commands = []

    def runner(cmd):
        commands.append(cmd[0])
        return 0

    out = render(spec, tmp_path, "offer", runner=runner)
    assert out.name == "offer.pdf"
    assert commands == ["pandoc", "weasyprint"]


def test_describe_names_the_choices():
    assert "Georgia 12 pt" in describe(parse_spec(spec_args()))
    assert "1 table" in describe(parse_spec(spec_args()))


def test_pipe_characters_in_cells_do_not_break_the_table():
    spec = parse_spec(spec_args(format="pdf", blocks=[{"type": "table", "headers": ["a"], "rows": [["x | y"]]}]))
    assert "x \\| y" in _markdown(spec)


# ---------- the agent tool ----------


def test_agent_makes_a_docx_and_delivers_it(tmp_path):
    delivered = []
    run = AgentRun(
        session=SimpleNamespace(rollback=lambda: None),
        scope=AgentScope("/raw", (), (), None, None, "c"),
        llm=None,
        search=lambda query, k, file_ids: [],
        limits=None,
        request="make a word doc of this letter",
        has_edit_files=False,
        confirmed=False,
        out_root=tmp_path / "outputs",
        publish=lambda built: delivered.append(built) or {"id": 9, "name": built.path.name, "fmt": built.fmt},
    )
    generator = run_tool(run, "make_document", spec_args())
    events = []
    while True:
        try:
            events.append(next(generator))
        except StopIteration as stop:
            result = stop.value
            break
    assert [e["event"] for e in events] == ["file"]
    assert delivered[0].fmt == "docx"
    assert delivered[0].path.name == "Offer-letter.docx"
    assert "Georgia 12 pt" in result.text
    assert not result.failed


def test_agent_gets_the_reason_when_the_spec_is_refused(tmp_path):
    run = AgentRun(
        session=SimpleNamespace(rollback=lambda: None),
        scope=AgentScope("/raw", (), (), None, None, "c"),
        llm=None,
        search=lambda query, k, file_ids: [],
        limits=None,
        request="make a pdf",
        has_edit_files=False,
        confirmed=False,
        out_root=tmp_path / "outputs",
        publish=lambda built: {},
    )
    generator = run_tool(run, "make_document", spec_args(format="xlsx", blocks=[{"type": "paragraph", "text": "x"}]))
    with pytest.raises(StopIteration) as stop:
        while True:
            next(generator)
    assert stop.value.value.failed
    assert "holds tables" in stop.value.value.text


def test_xlsx_header_takes_the_chosen_colour(tmp_path):
    path = render(parse_spec(spec_args(format="xlsx", style={"accent": "#1E5B3A"})), tmp_path, "pay")
    header = load_workbook(path).worksheets[0]["A1"]
    assert header.fill.fgColor.rgb.endswith("1E5B3A")
    assert header.font.bold


def test_a_first_heading_that_repeats_the_title_is_not_shown_twice(tmp_path):
    args = spec_args(title="Sales Summary", blocks=[{"type": "heading", "text": "sales summary.", "level": 1}, {"type": "paragraph", "text": "Body."}])
    spec = parse_spec(args)
    assert [b.kind for b in spec.blocks] == ["paragraph"]
    document = Document(render(spec, tmp_path, "summary"))
    texts = [p.text for p in document.paragraphs if p.text.strip()]
    assert texts.count("Sales Summary") == 1


def test_a_csv_is_made_from_the_table_blocks(tmp_path):
    spec = parse_spec(spec_args(format="csv"))
    path = render(spec, tmp_path, "pay")
    assert path.suffix == ".csv" and "Item,Amount" in path.read_text(encoding="utf-8-sig")


def test_text_and_items_given_the_wrong_way_round_are_understood():
    spec = parse_spec(spec_args(blocks=[
        {"type": "heading", "level": 1, "items": ["Quick start"]},
        {"type": "paragraph", "items": ["First line", "Second line"]},
        {"type": "bullets", "text": "- one" + chr(10) + "2. two"},
    ]))
    heading, paragraph, bullets = spec.blocks
    assert heading.text == "Quick start"
    assert "First line" in paragraph.text and "Second line" in paragraph.text
    assert bullets.items == ("one", "two")
