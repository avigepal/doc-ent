"""Client for llama-server's /v1/embeddings endpoint (--embedding mode),
served as its own process separate from the text/vision models — see
docker-compose.yml's commented-out llama-embed service.
"""

from __future__ import annotations

import logging
import math
import re

import httpx

logger = logging.getLogger(__name__)

# a server saying the input is longer than the model takes
_TOO_LONG = re.compile(r"too (?:large|long)|exceed|maximum context", re.IGNORECASE)
# not cut below this: a rejection at that length is about something else
_SHORTEST = 200

# ChunkRecord.embedding is a fixed pgvector Vector(1024) column (see
# app/models.py). Qwen3-Embedding-4B natively outputs 2560 dims, but it's
# trained with Matryoshka Representation Learning specifically so a
# prefix of its output can be used at a smaller dimension without the
# usual truncation quality loss — officially supported sizes include
# 1024. If you swap in a model whose native output is already 1024
# (e.g. BGE-M3), this is a no-op.
_TARGET_DIM = 1024


def _truncate_and_renormalize(vector: list[float], dim: int = _TARGET_DIM) -> list[float]:
    if len(vector) <= dim:
        return vector
    truncated = vector[:dim]
    norm = math.sqrt(sum(x * x for x in truncated))
    if norm == 0:
        return truncated
    return [x / norm for x in truncated]


class EmbeddingClient:
    def __init__(
        self,
        base_url: str,
        http_client: httpx.Client | None = None,
        model: str = "local",
        timeout: float = 60.0,
        api_key: str | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._client = http_client or httpx.Client(timeout=timeout)
        self._model = model
        self._api_key = api_key

    def embed(self, texts: list[str]) -> list[list[float]]:
        """One vector per text. A text longer than the model takes is embedded from its start and end (the
        stored text is not changed), so one long piece never fails a whole file or question."""
        if not texts:
            return []
        try:
            return self._request(texts)
        except httpx.HTTPStatusError as exc:
            if not _is_too_long(exc):
                raise
        return [self._embed_cut(text) for text in texts]

    def _embed_cut(self, text: str) -> list[float]:
        size = len(text)
        while True:
            try:
                [vector] = self._request([_ends(text, size)])
            except httpx.HTTPStatusError as exc:
                if not _is_too_long(exc) or size <= _SHORTEST:
                    raise
                size = max(_SHORTEST, size * 3 // 4)
                continue
            if size < len(text):
                logger.warning("embedding used %d of %d characters: the model takes no more", size, len(text))
            return vector

    def _request(self, texts: list[str]) -> list[list[float]]:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        response = self._client.post(
            f"{self._base_url}/v1/embeddings",
            json={"model": self._model, "input": texts},
            headers=headers,
        )
        response.raise_for_status()
        data = response.json()
        # OpenAI-shaped response: data["data"] is a list of {"index": i, "embedding": [...]}
        by_index = sorted(data["data"], key=lambda item: item["index"])
        return [_truncate_and_renormalize(item["embedding"]) for item in by_index]


def _ends(text: str, size: int) -> str:
    """The start and the end of a text, `size` characters in all: the start names the file and section, and
    in a long question the thing asked is often last."""
    if len(text) <= size:
        return text
    head = size // 2
    return f"{text[:head]}\n{text[-(size - head - 1):]}"


def _is_too_long(exc: httpx.HTTPStatusError) -> bool:
    return exc.response.status_code in (400, 413, 500) and bool(_TOO_LONG.search(exc.response.text))
