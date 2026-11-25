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
    r"|(?:i|we)(?:\s+(?:want|need)|\s+would\s+like|'d\s+like)\b(?:\s+you\s+to\b)?(?:\s+to\s+(?:get|have)\b)?\s*)",
    re.IGNORECASE,
)

# A message that starts like this asks for information, whatever else it mentions.
_ASKS = re.compile(
    r"^\W*(?:what|which|who|whom|whose|why|when|where|how|is|are|was|were|am|do|does|did|has|have|had|should|"
    r"find|search|look|tell|explain|describe)\b",
    re.IGNORECASE,
)

_WORK_VERB = re.compile(
    r"^\W*(?:make|build|create|generate|prepare|produce|compile|collect|convert|export|extract|pull|put|add|remove|"
    r"delete|change|edit|modify|update|replace|rename|fix|correct|proofread|translate|rewrite|rephrase|reword|"
    r"turn|save)\b",
    re.IGNORECASE,
)

_FORMATS = {
    "xlsx": r"(?:excel+|exel+|ecxel|exccel|xlsx?|spread\s?sheets?)",
    "csv": r"csv",
    "docx": r"(?:docx|word)",
    "pdf": r"pdf",
}
# what can stand directly before a format that is the result: "as a csv", "make excel", "a new excel"
_TARGET_BEFORE = (
    r"(?:\b(?:as|to|into|in)\s+(?:an?\s+)?"
    r"|\b(?:an?|me|need|want|make|build|create|generate|prepare|produce|export|give)\s+(?:(?:new|single|full|simple)\s+)?)"
)
# "excel of John Smith": the format opens the message
_OPENS_WITH = r"^\W*"
# a plural is a set of existing files ("excel files"), not one to make
_NOT_A_SOURCE = r"(?!\s+(?:files|sheets|documents|docs)\b)"
_WORD_IDIOM = re.compile(r"\bin\s+a\s+word\b", re.IGNORECASE)

_TARGETS = {
    fmt: re.compile(rf"(?:{_TARGET_BEFORE}|{_OPENS_WITH}){name}\b{_NOT_A_SOURCE}", re.IGNORECASE)
    for fmt, name in _FORMATS.items()
}
_FILES = re.compile(r"\b(?:these|those|all|attached|uploaded|my|the)\s+(?:\w+\s+)?(?:files|documents|docs|pdfs)\b", re.IGNORECASE)


def _without_opening(message: str) -> str:
    text = message.strip()
    while True:
        shorter = _OPENING.sub("", text, count=1)
        if shorter == text or not shorter.strip():
            return text
        text = shorter


def output_format_named(message: str) -> str | None:
    """The format the result should have ("make a exel" -> xlsx), or None. A file that is only where
    something comes from ("in the excel file", "from this pdf") is not one."""
    text = _WORD_IDIOM.sub(" ", _without_opening(message))
    for fmt, pattern in _TARGETS.items():
        if pattern.search(text):
            return fmt
    return None


def is_work_request(message: str) -> bool:
    text = _without_opening(message)
    if not text or _ASKS.match(text):
        return False
    return bool(_WORK_VERB.match(text)) or output_format_named(message) is not None


def is_question(message: str) -> bool:
    return not is_work_request(message) and looks_like_question(message)


def mentions_files(message: str) -> bool:
    return bool(_MENTIONS_FILE.search(message) or _FILES.search(message))
