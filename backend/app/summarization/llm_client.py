"""Thin client for llama.cpp's `llama-server`, which exposes an
OpenAI-compatible `/v1/chat/completions` endpoint. One instance per model
(text / vision / embeddings each run as their own llama-server process —
see docker-compose.yml's commented-out llama-* services).

An httpx.Client can be injected for testing (see tests/test_llm_client.py,
which uses httpx.MockTransport — no real network calls, no server needed).
"""

from __future__ import annotations

import json
import re
from typing import Iterator

import httpx


class ToolsUnsupported(Exception):
    """The server or the model cannot take tool calls (llama-server was started without --jinja, or the
    model's chat template has no tools)."""


class LlamaClient:
    def __init__(
        self,
        base_url: str,
        http_client: httpx.Client | None = None,
        model: str = "local",
        timeout: float = 120.0,
        api_key: str | None = None,
        default_body: dict | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._client = http_client or httpx.Client(timeout=timeout)
        # A string names the model. A callable is asked on every request, so a client can follow
        # whichever model is loaded (see app.llm_models.active_text_model).
        self._model = model
        self._api_key = api_key
        # Fields every chat request gets unless the caller sets them itself (see text_client_defaults).
        self._default_body = default_body or {}

    def _model_name(self) -> str:
        return self._model() if callable(self._model) else self._model

    def _with_defaults(self, extra_body: dict | None) -> dict:
        return {**self._default_body, **(extra_body or {})}

    def chat(
        self,
        system: str,
        user: str,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        extra_body: dict | None = None,
    ) -> str:
        """`max_tokens` caps the reply; `extra_body` merges extra fields into
        the request (e.g. a JSON `response_format`, or
        `chat_template_kwargs` to switch a reasoning model's thinking off).
        llama-server ignores fields it doesn't know."""
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        body: dict = {
            "model": self._model_name(),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        body.update(self._with_defaults(extra_body))
        response = self._client.post(
            f"{self._base_url}/v1/chat/completions",
            json=body,
            headers=headers,
        )
        response.raise_for_status()
        data = response.json()
        return data["choices"][0]["message"]["content"]

    def chat_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        temperature: float = 0.1,
        max_tokens: int = 2000,
        extra_body: dict | None = None,
    ) -> dict:
        """One turn of a tool-calling conversation: {"content": str, "tool_calls": [{"id", "name",
        "arguments"}]}, where arguments is the raw JSON text the model wrote."""
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        body: dict = {
            "model": self._model_name(),
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        body.update(self._with_defaults(extra_body))
        response = self._client.post(f"{self._base_url}/v1/chat/completions", json=body, headers=headers)
        if response.status_code in (400, 500) and re.search(r"tools?\b|jinja", response.text, re.IGNORECASE):
            raise ToolsUnsupported(response.text[:300])
        response.raise_for_status()
        message = response.json()["choices"][0]["message"]
        content = message.get("content") or ""
        calls = [
            {
                "id": str(call.get("id") or f"call_{i}"),
                "name": str((call.get("function") or {}).get("name") or ""),
                "arguments": _arguments_text((call.get("function") or {}).get("arguments")),
            }
            for i, call in enumerate(message.get("tool_calls") or [])
        ]
        if not calls and "<tool_call>" in content:
            # some servers return the call as text instead of tool_calls: read it from the text
            calls = _calls_in_text(content)
            if not calls:
                raise ToolsUnsupported("the server returned the tool call as text: " + content[:400])
        return {"content": content, "tool_calls": calls}

    def chat_with_image(
        self,
        system: str,
        user_text: str,
        image_data_url: str,
        temperature: float = 0.1,
        max_tokens: int = 2048,
    ) -> str:
        """One-shot vision request: the image goes in as an OpenAI-style
        `image_url` content part (a base64 data URL), which llama-server
        accepts when the model was started with an mmproj. max_tokens is
        capped so a model stuck repeating itself can't run unbounded."""
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        response = self._client.post(
            f"{self._base_url}/v1/chat/completions",
            json={
                "model": self._model_name(),
                "messages": [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_text},
                            {"type": "image_url", "image_url": {"url": image_data_url}},
                        ],
                    },
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            headers=headers,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"] or ""

    def chat_stream(
        self,
        system: str,
        user: str,
        temperature: float = 0.2,
        extra_body: dict | None = None,
    ) -> Iterator[str]:
        """Same request as chat(), but with stream=True — yields each
        token/delta as it arrives instead of waiting for the full
        response. OpenAI-compatible SSE: lines shaped "data: {...}",
        terminated by a literal "data: [DONE]" line."""
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
        body: dict = {
            "model": self._model_name(),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "stream": True,
        }
        body.update(self._with_defaults(extra_body))
        with self._client.stream(
            "POST",
            f"{self._base_url}/v1/chat/completions",
            json=body,
            headers=headers,
        ) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                payload = line[len("data: ") :]
                if payload == "[DONE]":
                    break
                delta = json.loads(payload)["choices"][0]["delta"].get("content")
                if delta:
                    yield delta


_TOOL_BLOCK = re.compile(r"<tool_call>(.*?)</tool_call>", re.DOTALL)
_XML_FUNCTION = re.compile(r"<function=([^>\s]+)>(.*?)</function>", re.DOTALL)
_XML_PARAMETER = re.compile(r"<parameter=([^>\s]+)>\s*(.*?)\s*</parameter>", re.DOTALL)


def _calls_in_text(content: str) -> list[dict]:
    """Tool calls written as text inside <tool_call> tags: JSON ({"name", "arguments"}) or the XML-like
    <function=name><parameter=key>value</parameter></function> form. Anything that cannot be read is skipped."""
    calls: list[dict] = []
    for i, block in enumerate(_TOOL_BLOCK.findall(content)):
        name, arguments = "", None
        try:
            parsed = json.loads(block.strip())
            if isinstance(parsed, dict) and parsed.get("name") and isinstance(parsed.get("arguments"), (dict, str)):
                name, arguments = str(parsed["name"]), parsed["arguments"]
        except ValueError:
            match = _XML_FUNCTION.search(block)
            if match:
                name = match.group(1)
                arguments = {}
                for key, raw in _XML_PARAMETER.findall(match.group(2)):
                    try:
                        arguments[key] = json.loads(raw)
                    except ValueError:
                        arguments[key] = raw
        if name and isinstance(arguments, (dict, str)):
            calls.append({"id": f"text_call_{i}", "name": name, "arguments": _arguments_text(arguments)})
    return calls


def _arguments_text(arguments) -> str:
    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments if arguments is not None else {})


def text_client_defaults(thinking: bool) -> dict:
    """The default body for the text model's client: thinking switched off unless asked for."""
    return {} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}
