"""Questions about attached files: every file is searched on its own, and none is cut off."""

from app.search.retrieval import RetrievedChunk
from app.search.scoped_retrieval import passages_per_file, retrieve_covering_files, threshold_for


def _chunk(path, score):
    return RetrievedChunk(file_path=path, heading="", text=f"{path} {score}", score=score)


class Index:
    """A fake ranked search: file id -> its passages, best first."""

    def __init__(self, by_file):
        self.by_file = by_file
        self.calls = []

    def search(self, k, file_ids):
        self.calls.append((k, file_ids))
        pool = [c for fid, chunks in self.by_file.items() if file_ids is None or fid in file_ids for c in chunks]
        return sorted(pool, key=lambda c: -c.score)[:k]


def test_a_weakly_matching_attached_file_still_has_passages():
    # report A matches the question far better, so a single search would return only A
    index = Index({1: [_chunk("a.pdf", 0.8 - i / 100) for i in range(10)], 2: [_chunk("b.pdf", 0.2), _chunk("b.pdf", 0.1)]})

    chunks = retrieve_covering_files(index.search, 6, [1, 2])

    assert {c.file_path for c in chunks} == {"a.pdf", "b.pdf"}
    assert index.calls == [(3, [1]), (3, [2])]
    assert [c.score for c in chunks] == sorted((c.score for c in chunks), reverse=True)


def test_one_file_or_a_folder_is_a_single_search():
    index = Index({1: [_chunk("a.pdf", 0.5)]})
    retrieve_covering_files(index.search, 6, [1])
    retrieve_covering_files(index.search, 6, None)
    assert index.calls == [(6, [1]), (6, None)]


def test_many_attached_files_are_searched_together():
    ids = list(range(1, 30))
    index = Index({i: [_chunk(f"{i}.pdf", 0.5)] for i in ids})
    retrieve_covering_files(index.search, 8, ids)
    assert index.calls == [(8, ids)]


def test_each_file_gets_at_least_two_passages():
    assert passages_per_file(8, 2) == 4
    assert passages_per_file(8, 10) == 2


def test_attached_files_are_never_cut_off_by_the_threshold():
    assert threshold_for([1, 2], 0.3) == 0.0
    assert threshold_for(None, 0.3) == 0.3
    assert threshold_for([], 0.3) == 0.3
