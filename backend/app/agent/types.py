"""Dataclasses shared by the file agent's modules."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

COLUMN_KINDS = ("text", "number", "date", "id", "email", "phone", "calculated")


@dataclass(frozen=True)
class AgentColumn:
    """A column of a spreadsheet to build. `kind` decides how its values are checked; "calculated" columns
    are worked out from others, so they are not looked up in the source."""

    name: str
    kind: str = "text"
    hint: str = ""


@dataclass
class Built:
    """A finished, checked file that has not been shown yet."""

    path: Path
    fmt: str
    note: str  # what the reply says about it
    source: str  # what its card says it was made from
    rows: int = 0


@dataclass
class NeedsPlan:
    """Reading this many documents takes minutes: the user confirms first, and `args` are run as they are."""

    text: str
    args: dict


class ToolProblem(Exception):
    """Something the model can act on (choose columns, narrow the scope, ask). The message goes back to it."""
