"""Dataclasses shared by the file agent's modules."""

from __future__ import annotations

from dataclasses import dataclass

COLUMN_KINDS = ("text", "number", "date", "id", "email", "phone", "calculated")


@dataclass(frozen=True)
class AgentColumn:
    """A column of a spreadsheet to build. `kind` decides how its values are checked; "calculated" columns
    are worked out from others, so they are not looked up in the source."""

    name: str
    kind: str = "text"
    hint: str = ""
