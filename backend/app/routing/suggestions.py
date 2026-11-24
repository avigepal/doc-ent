"""The reply when the router suggests an action instead of starting it (see router.decide_route with
model_routing): a full report, a spreadsheet or an edit. Each reads every document in scope or changes a
file, so the user confirms it with one click; the dashboard then sends the same message with that mode.

Events: meta, a short explanation as the answer text, one `suggestion` event for the button, extra.
"""

from __future__ import annotations

from typing import Iterator

from app.routing.router import Suggestion

BUTTON_LABELS = {
    "report": "Write the full report",
    "spreadsheet": "Build the spreadsheet",
    "edit": "Edit the file",
}


def suggestion_text(suggestion: Suggestion) -> str:
    if suggestion.mode == "report":
        return (
            "This asks for a **full report**: every passage of the documents in scope is read, which takes "
            "longer than a normal answer. Start it?"
        )
    if suggestion.mode == "spreadsheet":
        columns = f" with the columns **{', '.join(suggestion.columns)}**" if suggestion.columns else ""
        rows = {"document": " (one row per document)", "item": " (one row per item found)"}.get(suggestion.rows or "", "")
        return (
            f"This asks for a **spreadsheet**: I can read every document in scope and build an Excel file"
            f"{columns}{rows}. Build it?"
        )
    return "This asks to **change the attached file**. I can make the change and give you a new file to download. Go ahead?"


def suggestion_events(question: str, suggestion: Suggestion) -> Iterator[dict]:
    yield {"event": "meta", "data": {"sources": [], "grounded": False}}
    yield {"event": "token", "data": {"text": suggestion_text(suggestion)}}
    yield {
        "event": "suggestion",
        "data": {
            "mode": suggestion.mode,
            "label": BUTTON_LABELS[suggestion.mode],
            "question": question,
            "columns": list(suggestion.columns),
            "rows": suggestion.rows,
        },
    }
    yield {"event": "extra", "data": {"cross_doc": None, "statistical": None}}
