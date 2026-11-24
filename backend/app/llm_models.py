"""Load and unload the text models that the llama-server router serves.

llama-server in router mode lists every model it knows (text, embedding, reranker) with a status
of "loaded" or "unloaded". The dashboard only manages the text models, so anything started with
--embeddings or --reranking is left out, both from the list and from the load/unload calls.

Loading a text model here unloads the other text models first, because the GPU usually cannot hold
two of them at once. Loading is done by sending a one-token chat request: the router loads the
model on demand, and that is the same path a normal question takes.
"""

from __future__ import annotations

import time

import httpx

from app.config import settings

# Arguments that mark a model as something other than a chat model.
_NON_TEXT_FLAGS = ("--embeddings", "--reranking")

# How long a looked-up active model is trusted before asking the server again. A short answer
# keeps chat from asking the server on every single request; load and unload clear it at once.
_ACTIVE_TTL_SECONDS = 5.0
_active: dict = {"name": None, "at": 0.0}


class ModelServerError(Exception):
    """The llama-server could not be reached or refused the request."""


def _base() -> str:
    return settings.llama_text_url.rstrip("/")


def _headers() -> dict[str, str]:
    key = settings.llama_text_api_key
    return {"Authorization": f"Bearer {key}"} if key else {}


def _get_models(client: httpx.Client) -> list[dict]:
    response = client.get(f"{_base()}/models", headers=_headers())
    response.raise_for_status()
    return response.json().get("data", [])


def _is_text_model(entry: dict) -> bool:
    args = (entry.get("status") or {}).get("args") or []
    return not any(flag in args for flag in _NON_TEXT_FLAGS)


def _is_loaded(entry: dict) -> bool:
    # A plain llama-server (not router mode) serves one model and reports no status: it is loaded.
    status = entry.get("status")
    return status is None or status.get("value") == "loaded"


def list_text_models(client: httpx.Client | None = None) -> list[dict]:
    """The text models and whether each one is loaded now: [{"id": ..., "loaded": bool}]."""
    http = client or httpx.Client(timeout=15)
    try:
        entries = _get_models(http)
    except httpx.HTTPError as err:
        raise ModelServerError(f"model server unreachable: {err}") from err
    return [{"id": e["id"], "loaded": _is_loaded(e)} for e in entries if _is_text_model(e)]


def active_text_model() -> str:
    """The chat model chat should use: the text model that is loaded now. If none is loaded (or the
    model server cannot be reached), the LLAMA_TEXT_MODEL setting is used, as before."""
    now = time.monotonic()
    if _active["name"] and now - _active["at"] < _ACTIVE_TTL_SECONDS:
        return _active["name"]
    name = None
    try:
        name = next((m["id"] for m in list_text_models() if m["loaded"]), None)
    except ModelServerError:
        name = None
    name = name or settings.llama_text_model
    _active.update(name=name, at=now)
    return name


def forget_active_text_model() -> None:
    _active.update(name=None, at=0.0)


# What the user is told when a question needs the chat model and there is none to answer it.
MODEL_SERVER_OFFLINE_MESSAGE = (
    "The AI model server can't be reached, so no answer can be written. "
    "Check that llama-server is running (LLAMA_TEXT_URL), then ask again."
)
NO_MODEL_LOADED_MESSAGE = (
    "No chat model is loaded, so no answer can be written. "
    "Load one from the model menu at the top right, then ask again."
)
NO_TEXT_MODELS_MESSAGE = "The AI model server has no chat model set up, so no answer can be written."
EMBEDDING_OFFLINE_MESSAGE = (
    "The embedding model server can't be reached, so your documents can't be searched. "
    "Check that it is running (LLAMA_EMBED_URL), then ask again."
)


class ModelUnavailable(Exception):
    """A question needs the chat model and it cannot answer. str(err) is the message for the user."""


def check_text_model(client: httpx.Client) -> str | None:
    """None when a chat request can be answered, else the message for the user.

    A request can be answered when a text model is loaded, or when LLAMA_TEXT_MODEL names a text
    model the router knows (the router loads it on demand, which is how chat has always worked)."""
    try:
        models = list_text_models(client)
    except ModelServerError:
        return MODEL_SERVER_OFFLINE_MESSAGE
    if not models:
        return NO_TEXT_MODELS_MESSAGE
    if any(m["loaded"] for m in models):
        return None
    if settings.llama_text_model in {m["id"] for m in models}:
        return None
    return NO_MODEL_LOADED_MESSAGE


def text_model_problem() -> str | None:
    """check_text_model against the configured server, with a short timeout: this runs before every
    question that needs the model, so an unreachable server must fail fast."""
    with httpx.Client(timeout=5) as client:
        return check_text_model(client)


def explain_model_error(err: BaseException) -> str | None:
    """A plain message for an error raised while talking to the text or embedding server, or None
    when the error came from somewhere else (it is then shown as it is)."""
    if not isinstance(err, httpx.HTTPError):
        return None
    try:
        url = str(err.request.url)
    except RuntimeError:  # an error built without a request
        return None
    text_base = settings.llama_text_url.rstrip("/")
    embed_base = settings.llama_embed_url.rstrip("/")
    if embed_base and url.startswith(embed_base) and not url.startswith(text_base):
        return EMBEDDING_OFFLINE_MESSAGE if isinstance(err, httpx.TransportError) else None
    if not url.startswith(text_base):
        return None
    if isinstance(err, httpx.TransportError):
        return MODEL_SERVER_OFFLINE_MESSAGE
    # The server answered with an error: most often the model is not loaded (or failed to load).
    return text_model_problem() or f"The chat model refused the request ({err}). Try again, or load another model."


def _check_text_model(http: httpx.Client, model_id: str) -> None:
    known = {m["id"] for m in list_text_models(http)}
    if model_id not in known:
        raise KeyError(model_id)


def unload_text_model(model_id: str, client: httpx.Client | None = None) -> None:
    http = client or httpx.Client(timeout=60)
    try:
        _check_text_model(http, model_id)
        response = http.post(f"{_base()}/models/unload", json={"model": model_id}, headers=_headers())
        response.raise_for_status()
    except httpx.HTTPError as err:
        raise ModelServerError(f"could not unload {model_id}: {err}") from err
    finally:
        forget_active_text_model()


def load_text_model(model_id: str, client: httpx.Client | None = None) -> None:
    """Make model_id the only loaded text model. Other text models are unloaded first."""
    http = client or httpx.Client(timeout=600)
    try:
        _check_text_model(http, model_id)
        for entry in list_text_models(http):
            if entry["loaded"] and entry["id"] != model_id:
                http.post(f"{_base()}/models/unload", json={"model": entry["id"]}, headers=_headers()).raise_for_status()
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": "ok"}],
            "max_tokens": 1,
            "temperature": 0,
        }
        http.post(f"{_base()}/v1/chat/completions", json=body, headers=_headers()).raise_for_status()
    except httpx.HTTPError as err:
        raise ModelServerError(f"could not load {model_id}: {err}") from err
    finally:
        forget_active_text_model()
