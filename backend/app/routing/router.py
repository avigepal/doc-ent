"""Decide what a message needs before doing anything with it.

The assistant can do two things with a message:
  search -- answer from the user's documents (the default)
  chat   -- small talk that isn't about their documents
Editing a file is never guessed from the wording: the dashboard's Edit file
button sends mode "edit", which skips routing (see app/main.py).

Obvious cases are decided by rules, with no model call (free and
predictable). Only the ambiguous ones -- a follow-up like "give me more
information about this", or a message with a file attached that isn't
clearly a question or an edit -- go to the model, which also rewrites a
follow-up into a self-contained search query. Anything that goes wrong
(timeout, malformed reply) falls back to a plain search of the original
message, so routing can never block an answer.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Protocol, Sequence

from app.editing.literal import parse_replacement
from app.editing.styling import looks_like_style

logger = logging.getLogger(__name__)


# Shown in the dashboard while the work runs.
ROUTE_LABELS = {
    "search": "Searching your documents…",
    "edit": "Editing your file…",
    "chat": "Thinking…",
    "need_file": "",
    "keyword": "Finding matches…",
    "emails": "Looking through your emails…",
    "report": "Reading all your documents…",
    "report_refine": "Updating the report…",
    "spreadsheet": "Building your spreadsheet…",
    "report_plan": "",
    "compare": "Comparing your documents…",
    "task": "Working on it…",
    "suggest": "",
}


@dataclass(frozen=True)
class Suggestion:
    """An action offered to the user instead of started: they confirm it with one click."""

    mode: str  # "report" | "spreadsheet" | "edit"
    columns: tuple[str, ...] = ()  # spreadsheet: the columns the message asked for
    rows: str | None = None  # spreadsheet: "document" | "item", None when the model couldn't tell


@dataclass(frozen=True)
class RouteDecision:
    # "search" | "keyword" | "compare" | "chat" | "report" | "suggest" (with `suggestion`) | ...
    action: str
    query: str  # for search/compare: a self-contained question; keyword: the terms; otherwise the message
    source: str  # "rules" | "model" | "fallback"
    suggestion: Suggestion | None = None


class LLMClient(Protocol):
    def chat(self, system: str, user: str, temperature: float = 0.2, **kwargs) -> str: ...


# ---------- rules ----------

_EDIT_START = re.compile(
    r"^\W*(?:(?:please|kindly|pls)[\s,]+)?"
    r"(?:(?:can|could|would|will) you[\s,]+(?:please[\s,]+)?)?"
    r"(?:i (?:want|need|would like|'d like) you to[\s,]+)?"
    r"(?:rewrite|rephrase|reword|paraphrase|edit|modify|revise|update|change|translate|correct|fix|proofread|"
    r"polish|improve|reformat|restructure|reorgani[sz]e|shorten|condense|expand|simplify|redact|anonymi[sz]e|"
    r"rename|replace|remove|delete|insert|append|prepend|add|convert|transform|clean(?:\s+up)?|"
    r"make\s+(?:it|this|that|them|the)\b|turn\s+(?:it|this|that)\b|"
    r"(?:generate|create|produce|write|prepare)\s+(?:me\s+)?(?:a\s+|an\s+|the\s+)?"
    r"(?:new|edited|updated|modified|revised|corrected|translated|rewritten)\b)",
    re.IGNORECASE,
)

_EDIT_ANYWHERE = re.compile(
    r"\b(?:new|edited|updated|modified|revised|translated)\s+(?:file|version|document|copy)\b|\bsave (?:it )?as\b",
    re.IGNORECASE,
)

_QUESTION_START = re.compile(
    r"^\W*(?:what|how|why|when|where|who|whom|whose|which|is|are|was|were|do|does|did|can|could|should|would|"
    r"will|tell me|explain|describe|show|list|give me|summari[sz]e|find|search)\b",
    re.IGNORECASE,
)


# "this document", "my file", "the attached report": the message points at a
# file the user is expected to have attached.
_MENTIONS_FILE = re.compile(
    r"\b(?:this|that|the|my|attached|uploaded)\s+(?:\w+\s+){0,2}"
    r"(?:file|document|doc|pdf|report|text|resume|cv|letter|spreadsheet|sheet|contract|article|essay|"
    r"presentation|slides?|paper|page|notes?)\b",
    re.IGNORECASE,
)


# "full report on this person", "write a detailed profile of Asha": a request
# for everything the documents say about a subject. The subject has to follow
# ("on/about/of/for"), so "summarize the complete report" -- a question about a
# file that happens to be a report -- is not one.
_REPORT_REQUEST = re.compile(
    r"\b(?:full|complete|detailed|comprehensive|in[- ]depth|thorough)\s+"
    r"(?:report|profile|dossier|biography|write[- ]?up|background(?:\s+check)?)\s+(?:on|about|of|for)\b"
    r"|\b(?:make|write|prepare|generate|create|produce|compile|build)\s+(?:me\s+)?(?:a\s+|an\s+|the\s+)?"
    r"(?:\w+\s+){0,2}(?:report|profile|dossier|biography)\s+(?:on|about|of|for)\b",
    re.IGNORECASE,
)


def looks_like_report(message: str) -> bool:
    return bool(_REPORT_REQUEST.search(message))


# A follow-up that changes a report just written ("add a section on education",
# "make it shorter", "translate it to Hindi"). Only applied when the chat's last
# reply was a full report, and it has to refer to the report or its parts, so a
# fresh question ("who is the author?") never counts.
_REFINE_VERB = re.compile(
    r"^\W*(?:(?:please|kindly|pls|also|now|and)[\s,]+)*(?:(?:can|could|would|will) you[\s,]+(?:please[\s,]+)?)?"
    r"(?:add|include|put|insert|append|remove|drop|delete|cut|shorten|condense|expand|elaborate|extend|"
    r"rewrite|rephrase|reword|reformat|restructure|reorgani[sz]e|translate|convert|change|update|redo|"
    r"improve|simplify|make|turn)\b",
    re.IGNORECASE,
)
_REFINE_TARGET = re.compile(
    r"\b(?:it|this|that|these|them|report|section|sections|summary|overview|conclusion|heading|headings|"
    r"paragraph|bullets?|table|tone|shorter|longer|briefer|formal|concise|detail|details|more|less|"
    r"language|hindi|english|gujarati|spanish|french|german)\b|\bin (?:a )?\w+ (?:tone|style|format)\b",
    re.IGNORECASE,
)
_MAX_REFINEMENT_CHARS = 240


def looks_like_report_refinement(message: str) -> bool:
    text = message.strip()
    if not text or len(text) > _MAX_REFINEMENT_CHARS or text.endswith("?"):
        return False
    return bool(_REFINE_VERB.search(text) and _REFINE_TARGET.search(text))


def looks_like_edit(message: str) -> bool:
    return bool(_EDIT_START.search(message) or _EDIT_ANYWHERE.search(message))


def looks_like_question(message: str) -> bool:
    return message.rstrip().endswith("?") or bool(_QUESTION_START.search(message))


def asks_for_change(message: str) -> bool:
    """The message itself asks for a change to a file: an edit verb, a
    replacement ("instead of X I want Y") or a styling request. A model that
    says "edit" about anything else ("mad", "ok", a bare word) is guessing."""
    return looks_like_edit(message) or looks_like_style(message) or parse_replacement(message) is not None


# ---------- model router ----------

# What the model may choose. "search" is the old name of "answer" and is still accepted.
ACTIONS = ("answer", "search", "keyword", "compare", "chat", "report", "spreadsheet", "edit")
# Started only after the user confirms: they read every document (slow) or change a file.
SUGGESTED_ACTIONS = ("report", "spreadsheet", "edit")

ROUTER_SYSTEM_PROMPT = (
    "You route one message in Docent, an assistant that answers from the user's own documents.\n"
    'Reply with JSON only: {"action": "...", "query": "...", "columns": ["..."], "rows": "document" | "item" | ""}.\n'
    "Actions:\n"
    "- answer: the user wants information from their documents: a question, or a short phrase naming what "
    'they want ("seller name" means "What is the seller name?"). The default when unsure.\n'
    "- keyword: the user wants to know WHERE an exact term, code, ID or name appears, not what it says "
    '("ZX-90417", "where is Acme mentioned"). "query" is the term only.\n'
    "- compare: the user asks how documents differ, agree, contradict or relate to each other.\n"
    "- chat: greetings, thanks, or questions about using the assistant itself. Never for a question about facts.\n"
    "- report: the user asks for a full or complete report, profile or dossier covering everything the "
    "documents say about a subject.\n"
    "- spreadsheet: the user asks for an Excel file, spreadsheet, CSV or a table of many items to download. "
    'Put the column names they ask for in "columns", and in "rows" "document" when each document is one row '
    'or "item" when a document can hold several (every invoice, every person).\n'
    "- edit: the user asks to change an attached file (rewrite, translate, restyle, replace text). Only when "
    "files are attached.\n"
    'For answer and compare, "query" is the message rewritten as a complete, self-contained question: keep '
    'what the user asked for and name what "this", "it" or "that one" refers to, from the earlier '
    'conversation. Example: earlier question "How do I enable Wake-on-LAN?", new message "give me more '
    'information about this" -> query "Give me more detailed information about how to enable Wake-on-LAN". '
    'For report and spreadsheet, "query" is the request restated clearly. For chat and edit, repeat the '
    "message unchanged."
)

_ROUTER_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"enum": list(ACTIONS)},
        "query": {"type": "string"},
        "columns": {"type": "array", "items": {"type": "string"}},
        "rows": {"enum": ["document", "item", ""]},
    },
    "required": ["action", "query"],
}

# Constrained JSON where the server supports it, and no thinking phase --
# routing has to cost about a second, not a reasoning session.
_ROUTER_BODY = {
    "response_format": {"type": "json_object", "schema": _ROUTER_SCHEMA},
    "chat_template_kwargs": {"enable_thinking": False},
}
_ROUTER_BODY_PLAIN = {"chat_template_kwargs": {"enable_thinking": False}}

_MAX_QUERY_CHARS = 500
_TURN_CHARS = 300
_MAX_SUGGESTED_COLUMNS = 20

# Wording that may ask for more than an answer (a report, a spreadsheet, a comparison, an edit). A
# plain first question without any of it is searched straight away, with no model call.
_NEEDS_A_DECISION = re.compile(
    r"\b(?:excel|xlsx|csv|spreadsheet|sheet|table|columns?|rows?|tabulate|export|download|"
    r"report|profile|dossier|compar\w*|differ\w*|discrepanc\w*|contradict\w*|versus|vs)\b",
    re.IGNORECASE,
)


def _format_context(history: Sequence[tuple[str, str]], attachment_names: Sequence[str]) -> str:
    lines = []
    if attachment_names:
        lines.append("Attached files: " + ", ".join(attachment_names))
    else:
        lines.append("Attached files: none")
    if history:
        lines.append("Earlier in this conversation:")
        for question, answer in history:
            lines.append(f"User: {question[:_TURN_CHARS]}")
            lines.append(f"Assistant: {answer[:_TURN_CHARS]}")
    return "\n".join(lines)


def _extract_json(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in router reply")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("router reply is not an object")
    return data


def _ask_model(
    message: str,
    history: Sequence[tuple[str, str]],
    attachment_names: Sequence[str],
    llm: LLMClient,
) -> dict:
    user = f"{_format_context(history, attachment_names)}\n\nNew message: {message}"
    try:
        raw = llm.chat(ROUTER_SYSTEM_PROMPT, user, temperature=0.0, max_tokens=300, extra_body=_ROUTER_BODY)
    except Exception:
        # A server that rejects the response_format field: retry without it
        # (the reply is parsed defensively either way).
        raw = llm.chat(ROUTER_SYSTEM_PROMPT, user, temperature=0.0, max_tokens=300, extra_body=_ROUTER_BODY_PLAIN)
    return _extract_json(raw)


def _columns(raw) -> tuple[str, ...]:
    names: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        name = " ".join(str(item).split())[:60] if isinstance(item, (str, int, float)) else ""
        if name and name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return tuple(names[:_MAX_SUGGESTED_COLUMNS])


def _normalize(data: dict, message: str, has_attachments: bool) -> RouteDecision:
    action = str(data.get("action", "")).strip().lower()
    query = str(data.get("query", "")).strip()
    if action not in ACTIONS:
        return RouteDecision("search", message, "fallback")
    if action == "answer":
        action = "search"

    # With files attached the user is almost always asking about them.
    if action == "chat" and has_attachments:
        action = "search"
    # Editing is suggested only for an attached file and a message that asks for a change: a model
    # that says "edit" about anything else ("mad", "ok", a bare word) is guessing.
    if action == "edit" and not (has_attachments and asks_for_change(message)):
        action = "search"

    if action in SUGGESTED_ACTIONS:
        rows = str(data.get("rows") or "").strip().lower()
        suggestion = Suggestion(
            mode=action,
            columns=_columns(data.get("columns")) if action == "spreadsheet" else (),
            rows=rows if action == "spreadsheet" and rows in ("document", "item") else None,
        )
        return RouteDecision("suggest", message, "model", suggestion)

    if action == "keyword":
        return RouteDecision("keyword", query or message, "model")
    if action == "chat" or not query or len(query) > _MAX_QUERY_CHARS:
        query = message
    return RouteDecision(action, query, "model")


def decide_route(
    message: str,
    *,
    has_attachments: bool,
    history: Sequence[tuple[str, str]],
    llm: LLMClient,
    attachment_names: Sequence[str] = (),
    documents_only: bool = False,
    model_routing: bool = False,
    agent: bool = False,
) -> RouteDecision:
    """What to do with a message the dashboard's toggles left open.

    documents_only: a question is never sent to chat (where the model answers from its own
    knowledge) -- it is searched in the documents in scope; only small talk is chat.

    model_routing: every message the rules can't settle goes to the model, which picks between
    answering, a keyword lookup, a comparison and chat, and may SUGGEST a full report, a spreadsheet or
    an edit (action "suggest"). Suggestions are never started here: the user confirms them. Without it,
    only follow-ups and unclear messages with files attached go to the model, as before.

    agent: what would be suggested is done instead, by the file agent (action "task", app/agent)."""
    text = message.strip()
    if agent:
        from app.agent.intent import is_work_request

        if is_work_request(text) and not looks_like_report(text):
            return RouteDecision("task", text, "rules")

    # 1. Rules: no model call.
    # a request for everything about a subject: offered as a full report, which the user starts
    if looks_like_report(text):
        if model_routing and not agent:
            return RouteDecision("suggest", text, "rules", Suggestion("report"))
        return RouteDecision("report", text, "rules")
    # "summarize this file", "what does the document say": a question about the
    # attached file, nothing to resolve or rewrite
    if has_attachments and looks_like_question(text) and _MENTIONS_FILE.search(text):
        return RouteDecision("search", text, "rules")
    ambiguous_with_files = has_attachments and not looks_like_question(text)
    if not history and not ambiguous_with_files:
        # a plain first question is searched at once; anything else is the model's call
        if not model_routing or (looks_like_question(text) and not _NEEDS_A_DECISION.search(text)):
            return RouteDecision("search", text, "rules")

    # 2. The model decides -- and rewrites a follow-up into a standalone query.
    # Never allowed to stop an answer.
    try:
        decision = _normalize(_ask_model(text, history, attachment_names, llm), text, has_attachments)
        if agent and decision.action == "suggest":
            return RouteDecision("task", text, decision.source)
        if not model_routing and decision.action not in ("search", "chat"):
            decision = RouteDecision("search", decision.query, decision.source)
        if documents_only and decision.action == "chat" and looks_like_question(text):
            return RouteDecision("search", text, decision.source)
        return decision
    except Exception:
        logger.warning("routing model call failed; falling back to search", exc_info=True)
        return RouteDecision("search", text, "fallback")
