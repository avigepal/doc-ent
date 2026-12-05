"""What a message is asking for, from its wording alone (no model call).

A work request asks for something to be made or changed ("make a excel of John Smith", "now as csv").
A question asks for information. Neither: a bare phrase ("Seller name") or small talk, left to the router.
"""

from __future__ import annotations

import re

from app.routing.router import _MENTIONS_FILE, looks_like_question

# "can you please ...", "i would like you to ...", "now ...": nothing to do with what is asked
_OPENING = re.compile(
    r"^\W*(?:(?:please|pls|plz|kindly|ok|okay|hey|hi|hello|now|also|and|then|so)\b[\s,]*"
    r"|(?:can|could|would|will)\s+you\b[\s,]*"
    r"|(?:can|could|may)\s+(?:i|we)\s+(?:get|have)\b\s*"
    r"|is\s+it\s+possible\s+(?:for\s+you\s+)?to\b\s*"
    r"|what\s+(?:i|we)\s+(?:want|need)\s+is\b\s*"
    r"|(?:i|we)(?:\s+(?:want|need)|\s+would\s+like|'d\s+like)\b(?:\s+you\s+to\b)?(?:\s+to\s+(?:get|have)\b)?\s*)",
    re.IGNORECASE,
)

# A message that starts like this asks for information, whatever else it mentions.
_ASKS = re.compile(
    r"^\W*(?:(?:what|who|where|when|how|why)(?:'?s|'?re)?|which|whom|whose|is|are|was|were|am|do|does|did|has|have|"
    r"had|should|there|find|search|look|tell|explain|describe|count|know|to\s+know)\b",
    re.IGNORECASE,
)
# ... except that looking may only be the first half: "find all invoices and put them in an excel"
_LOOKS = re.compile(r"^\W*(?:find|search|look|read|check|open|go|take|get|collect)\b", re.IGNORECASE)
_THEN_MAKE = re.compile(
    r"\b(?:and|then)\s+(?:then\s+)?(?=(?:put|make|create|build|export|save|convert|prepare|generate|produce)\b)", re.IGNORECASE
)

_VERBS = (
    "make|build|create|generate|prepare|produce|compile|collect|convert|export|extract|pull|put|add|remove|delete|change|"
    "edit|modify|update|replace|rename|fix|correct|proofread|translate|rewrite|rephrase|reword|turn|save|merge|combine"
)
# The verb has to act on something: "change the date", "put john's data into ...". A bare noun after it may
# as well be the subject of a question ("Change order 12", "Export duty rates").
_OBJECT = (
    r"(?:an?|the|this|that|these|those|it|them|all|each|every|any|some|another|both|me|us|my|our|your|his|her|its|their|new|"
    r"\w+[\u2019']s)\b"
)
_WORK = re.compile(rf"^\W*(?:{_VERBS})\s+(?:up\s+|out\s+)?{_OBJECT}", re.IGNORECASE)
# Verbs after which a format is the result wanted: "list all invoices in excel", "give me an excel of ..."
_WANTS_RESULT = re.compile(rf"^\W*(?:{_VERBS}|list|give|show|send|summari[sz]e|get|tabulate)\b", re.IGNORECASE)

_FORMATS = {
    "xlsx": r"(?:excel+|exel+|ecxel|exccel|xlsx?|spread\s?sheets?)",
    "csv": r"csv",
    "docx": r"(?:docx|word)",
    "pdf": r"pdf",
}
_WORD_IDIOM = re.compile(r"\bin\s+a\s+word\b|\bword\s+(?:for|by)\s+word\b|\bword\s+(?:count|limit)\b", re.IGNORECASE)
# a plural is a set of existing files ("excel files"), not one to make
_NOT_A_SOURCE = r"(?!\s+(?:files|sheets|documents|docs)\b)"
_NOT_FROM = r"(?<!\bfrom )(?<!\bof )(?<!\binside )(?<!\bwithin )(?<!\busing )"


def _targets(before: str, after: str = "") -> dict[str, re.Pattern]:
    return {
        fmt: re.compile(rf"{before}{name}\b{_NOT_A_SOURCE}{after}", re.IGNORECASE) for fmt, name in _FORMATS.items()
    }


# "as a csv", "into excel", "convert to pdf"
_TO_FORMAT = _targets(r"\b(?:as|to|into)\s+(?:an?\s+)?")
# "in excel", "make excel", "give me an excel": only after a verb that asks for a result
_RESULT_FORMAT = _targets(
    r"(?:\bin\s+(?:an?\s+)?"
    rf"|{_NOT_FROM}\b(?:an?|new)\s+(?:(?:new|single|full|simple)\s+)?"
    rf"|^\W*(?:{_VERBS}|give|send|get)\s+(?:me\s+|us\s+)?)"
)
# "in csv please", "same thing in excel": a follow-up that is only about the format
_FOLLOW_UP = _targets(r"^\W*(?:(?:the\s+)?same(?:\s+thing)?|it|this|that|these|those|them|all)?\W*(?:but\s+)?in\s+(?:an?\s+)?")
# "excel of John Smith", "a spreadsheet of all employees"
_OPENS_WITH = _targets(r"^\W*(?:an?\s+)?(?:new\s+)?", r"(?:\s+(?:file|sheet|report|version|list))?\s+(?:of|for|from|with|containing)\b")

# "details of x in xlsx", "all data about John in excel please": no verb, but details about something,
# then a format the message ends on, ask for that file. "in the excel file" is where they are, not the result.
_DETAILS = re.compile(
    r"^\W*(?:(?:all|the|full|complete)\s+){0,2}(?:details?|data|info|information|everything|records?)\s+"
    r"(?:of|about|for|on|regarding)\b",
    re.IGNORECASE,
)
_ENDS_IN_FORMAT = _targets(r"\b(?:in|as|into)\s+(?:an?\s+)?", r"(?:\s+(?:file|sheet|format))?(?:\s+please)?\W*$")

_FILES = re.compile(r"\b(?:these|those|all|attached|uploaded|my|the)\s+(?:\w+\s+)?(?:files|documents|docs|pdfs)\b", re.IGNORECASE)


def _without_opening(message: str) -> str:
    text = message.strip()
    while True:
        shorter = _OPENING.sub("", text, count=1)
        if shorter == text or not shorter.strip():
            return text
        text = shorter


def _request(message: str) -> str:
    """The part of the message that says what to do."""
    text = _WORD_IDIOM.sub(" ", _without_opening(message))
    if _LOOKS.match(text):
        parts = _THEN_MAKE.split(text, maxsplit=1)
        if len(parts) == 2:
            return parts[1]
    return text


def _first(patterns: dict[str, re.Pattern], text: str) -> str | None:
    return next((fmt for fmt, pattern in patterns.items() if pattern.search(text)), None)


def output_format_named(message: str) -> str | None:
    """The format the result should have ("make a exel" -> xlsx), or None. A file that is only where
    something comes from ("in the excel file", "I uploaded a csv") is not one."""
    text = _request(message)
    if _ASKS.match(text):
        return None
    found = _first(_TO_FORMAT, text) or _first(_OPENS_WITH, text) or _first(_FOLLOW_UP, text)
    if found is None and _WANTS_RESULT.match(text):
        found = _first(_RESULT_FORMAT, text)
    if found is None and _DETAILS.match(text):
        found = _first(_ENDS_IN_FORMAT, text)
    return found


def is_work_request(message: str) -> bool:
    text = _request(message)
    if not text or _ASKS.match(text):
        return False
    return bool(_WORK.match(text)) or output_format_named(message) is not None


def is_question(message: str) -> bool:
    return not is_work_request(message) and looks_like_question(message)


def mentions_files(message: str) -> bool:
    return bool(_MENTIONS_FILE.search(message) or _FILES.search(message))


def carries_text(message: str) -> bool:
    """The message brings the text to work on ("rewrite this letter: Dear Sir, ..."), so it is not about a file."""
    text = message.strip()
    return len(text) > 300 or "\n" in text or bool(re.search(r":\s*\S.{39,}", text))


def same_words(a: str, b: str) -> bool:
    return re.findall(r"\w+", a.casefold()) == re.findall(r"\w+", b.casefold())
