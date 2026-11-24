"""Retrieval for a question asked about files the user attached to the chat.

A normal search ranks passages from the whole scope together, so with two attached reports the
best-matching one can fill every slot and the other is never read -- and a comparison of the two
then has only one side. When the user names the files, each one gets its own share of passages.

The similarity threshold is not applied to attached files either: the user picked them, so a
weak match is still the material to answer from (the model is told to say what they don't cover).
"""

from __future__ import annotations

import math
from typing import Callable

from app.search.retrieval import RetrievedChunk

# Above this many attached files, one ranked search over all of them is used, as for a folder.
MAX_FILES_SEARCHED_ONE_BY_ONE = 10
MIN_PASSAGES_PER_FILE = 2


def passages_per_file(k: int, n_files: int) -> int:
    return max(MIN_PASSAGES_PER_FILE, math.ceil(k / max(n_files, 1)))


def retrieve_covering_files(
    search: Callable[[int, list[int] | None], list[RetrievedChunk]],
    k: int,
    file_ids: list[int] | None,
) -> list[RetrievedChunk]:
    """`search(k, file_ids)` runs one ranked search. Without attached files (or with too many) it is
    called once as usual; with a few, once per file, and the results are merged best first."""
    ids = list(dict.fromkeys(file_ids or []))
    if len(ids) < 2 or len(ids) > MAX_FILES_SEARCHED_ONE_BY_ONE:
        return search(k, file_ids)
    per_file = passages_per_file(k, len(ids))
    merged: list[RetrievedChunk] = []
    for file_id in ids:
        merged.extend(search(per_file, [file_id]))
    return sorted(merged, key=lambda c: -c.score)


def threshold_for(file_ids: list[int] | None, default: float) -> float:
    """No cut-off for files the user attached; the usual one for a folder or the whole library."""
    return 0.0 if file_ids else default
