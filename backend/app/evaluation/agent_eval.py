"""Trying the file agent against the real models: does each request end in the file it asked for?

Run it where the API's settings are (the api container), with the API running and a chat model loaded:

    python -m app.evaluation.agent_eval --folder hr --person "Asha Rao"

--folder is a folder of documents to work in, --person somebody they mention. First it checks that the model
server takes tool calls, then it runs agent_cases.json and prints a line per case. It makes real files (they
show on the History page) and deletes the chats it made. BEARER_TOKEN is read from the environment.

Pure scoring lives in score_case, so it can be unit-tested without a model.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Iterable

CASES_PATH = Path(__file__).with_name("agent_cases.json")
Events = list[tuple[str, dict]]


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def fill(case: dict, person: str) -> dict:
    return {**case, "turns": [t.replace("{person}", person) for t in case["turns"]]}


def read_events(lines: Iterable[bytes]) -> Events:
    events: Events = []
    name = ""
    for raw in lines:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("event: "):
            name = line[len("event: ") :]
        elif line.startswith("data: "):
            events.append((name, json.loads(line[len("data: ") :])))
    return events


def score_case(case: dict, events: Events, seconds: float) -> dict:
    """What the last turn of a case did. `file`: the formats it must make (null: none), `route`: the routes it
    may end on, `may_ask`: whether a question is fine."""
    made = [data.get("fmt") for name, data in events if name == "file"]
    routes = [data.get("action") for name, data in events if name == "route"]
    error = next((data.get("message", "error") for name, data in events if name == "error"), "")
    expected = case.get("file")
    score = {
        "question": case.get("question") or case["turns"][-1],
        "file_ok": bool(set(made) & set(expected)) if expected else not made,
        "route_ok": not case.get("route") or (bool(routes) and routes[-1] in case["route"]),
        "question_ok": bool(case.get("may_ask")) or not any(name == "choices" for name, _ in events),
        "error": error,
        "seconds": round(seconds, 1),
    }
    return {**score, "ok": score["file_ok"] and score["route_ok"] and score["question_ok"] and not error}


def check_tool_calls() -> str | None:
    """None when the model server takes tool calls, else what is wrong."""
    from app.summarization.llm_client import ToolsUnsupported
    from app.tasks.correlate import _text_llm

    tool = {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List the user's files.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    try:
        reply = _text_llm.chat_tools([{"role": "user", "content": "List my files with the tool."}], [tool])
    except ToolsUnsupported as exc:
        return f"the model server refused tool calls ({exc}). Start llama-server with --jinja"
    if not reply["tool_calls"]:
        return f"the model answered in words instead of calling the tool: {reply['content'][:200]!r}"
    return None


def _request(base: str, token: str, method: str, path: str, body: dict | None = None):
    return urllib.request.urlopen(
        urllib.request.Request(
            f"{base.rstrip('/')}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method=method,
        ),
        timeout=1800,
    )


def _ask(base: str, token: str, folders: list[str], chat: str, question: str) -> Events:
    body = {"question": question, "folders": folders, "conversation_id": chat}
    with _request(base, token, "POST", "/query/stream", body) as response:
        events = read_events(response)
    if any(name == "route" and data.get("action") == "task_plan" for name, data in events):
        # many documents: press "Build it"
        with _request(base, token, "POST", "/query/stream", {**body, "confirm_task": True}) as response:
            events += read_events(response)
    return events


def run_case(base: str, token: str, folders: list[str], case: dict) -> dict:
    chat = f"agent-eval-{uuid.uuid4().hex}"
    started, events = time.monotonic(), []
    try:
        for question in case["turns"]:
            started = time.monotonic()
            events = _ask(base, token, folders, chat, question)
        return score_case(case, events, time.monotonic() - started)
    finally:
        try:
            _request(base, token, "DELETE", f"/history/conversations/{urllib.parse.quote(chat)}").close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Try the file agent against the real models.")
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--folder", action="append", default=[], help="a folder to work in (repeat for more)")
    parser.add_argument("--person", required=True, help="somebody the documents mention")
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    args = parser.parse_args()

    token = os.environ.get("BEARER_TOKEN", "")
    if not token:
        raise SystemExit("set BEARER_TOKEN in the environment")
    problem = check_tool_calls()
    print(f"tool calls: {problem or 'ok'}")
    scores = [run_case(args.base, token, args.folder, fill(c, args.person)) for c in load_cases(args.cases)]
    for s in scores:
        failed = [k for k in ("file_ok", "route_ok", "question_ok") if not s[k]]
        print(f"{'PASS' if s['ok'] else 'FAIL'}  {s['seconds']:>6}s  {s['question']}  {', '.join(failed)} {s['error']}")
    print(f"{sum(s['ok'] for s in scores)} of {len(scores)} passed")


if __name__ == "__main__":
    main()
