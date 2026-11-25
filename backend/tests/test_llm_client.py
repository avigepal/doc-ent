import json

import httpx
import pytest

from app.summarization.llm_client import LlamaClient, ToolsUnsupported


def _client_with_transport(handler) -> LlamaClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)
    return LlamaClient(base_url="http://llama-text:8080", http_client=http_client, model="qwen3-30b")


def test_chat_posts_openai_shaped_request_and_parses_response():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "a tight summary"}}]},
        )

    client = _client_with_transport(handler)
    result = client.chat(system="You summarize text.", user="long document text")

    assert captured["url"] == "http://llama-text:8080/v1/chat/completions"
    assert captured["body"]["model"] == "qwen3-30b"
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "You summarize text."},
        {"role": "user", "content": "long document text"},
    ]
    assert result == "a tight summary"


def test_chat_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "server exploded"})

    client = _client_with_transport(handler)

    with pytest.raises(httpx.HTTPStatusError):
        client.chat(system="sys", user="user")


def _sse(*deltas: str) -> bytes:
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': d}}]})}" for d in deltas]
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


def test_chat_stream_yields_each_delta_in_order():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, content=_sse("Hel", "lo", " world"))

    client = _client_with_transport(handler)

    pieces = list(client.chat_stream(system="sys", user="hi"))

    assert pieces == ["Hel", "lo", " world"]


def test_chat_stream_stops_at_done_and_skips_empty_deltas():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse("a", "", "b"))

    client = _client_with_transport(handler)

    assert list(client.chat_stream(system="sys", user="hi")) == ["a", "b"]


def _capturing(default_body):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if body.get("stream"):
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return LlamaClient(base_url="http://t:8080", http_client=http_client, default_body=default_body), sent


def test_default_body_switches_thinking_off_on_chat_and_stream():
    from app.summarization.llm_client import text_client_defaults

    client, sent = _capturing(text_client_defaults(thinking=False))
    client.chat("s", "u")
    list(client.chat_stream("s", "u"))
    assert all(b["chat_template_kwargs"] == {"enable_thinking": False} for b in sent)


def test_a_caller_body_wins_over_the_default():
    from app.summarization.llm_client import text_client_defaults

    client, sent = _capturing(text_client_defaults(thinking=False))
    client.chat("s", "u", extra_body={"chat_template_kwargs": {"enable_thinking": True}})
    assert sent[0]["chat_template_kwargs"] == {"enable_thinking": True}


def test_thinking_on_adds_nothing():
    from app.summarization.llm_client import text_client_defaults

    client, sent = _capturing(text_client_defaults(thinking=True))
    client.chat("s", "u")
    assert "chat_template_kwargs" not in sent[0]


# ---------- tool calls ----------

TOOLS = [{"type": "function", "function": {"name": "list_files", "description": "d", "parameters": {"type": "object", "properties": {}}}}]


def _tool_client(handler):
    return LlamaClient("http://x", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _tool_reply(message):
    return httpx.Response(200, json={"choices": [{"message": message}]})


def test_chat_tools_sends_tools_and_parses_calls():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return _tool_reply(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}],
            }
        )

    reply = _tool_client(handler).chat_tools([{"role": "user", "content": "hi"}], TOOLS)
    assert seen["tools"] == TOOLS and seen["tool_choice"] == "auto"
    assert seen["messages"] == [{"role": "user", "content": "hi"}]
    assert reply["content"] == ""
    assert reply["tool_calls"] == [{"id": "c1", "name": "list_files", "arguments": "{}"}]


def test_chat_tools_merges_the_clients_default_body():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return _tool_reply({"content": "done"})

    client = LlamaClient(
        "http://x",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        default_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    reply = client.chat_tools([], TOOLS)
    assert seen["chat_template_kwargs"] == {"enable_thinking": False}
    assert reply == {"content": "done", "tool_calls": []}


@pytest.mark.parametrize("status,body", [(400, "tools param requires --jinja flag"), (500, "this template does not support Tools")])
def test_chat_tools_unsupported_server(status, body):
    with pytest.raises(ToolsUnsupported):
        _tool_client(lambda request: httpx.Response(status, text=body)).chat_tools([], TOOLS)


def test_chat_tools_passes_other_server_errors_on():
    with pytest.raises(httpx.HTTPStatusError):
        _tool_client(lambda request: httpx.Response(503, text="busy")).chat_tools([], TOOLS)


def test_tool_call_left_in_text_is_unsupported():
    with pytest.raises(ToolsUnsupported):
        _tool_client(lambda request: _tool_reply({"content": '<tool_call>{"name": "list_files"}</tool_call>'})).chat_tools([], TOOLS)
