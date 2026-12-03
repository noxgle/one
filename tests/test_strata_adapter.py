"""StrataAdapter unit tests.

All HTTP is faked (no network, no running Strata server).
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import dataclasses
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.providers.llama_cpp import LlamaCppAdapter
from one.providers.openai_compatible import OpenAICompatibleAdapter
from one.providers.registry import build_provider_registry, supported_provider_names
from one.providers.strata import DEFAULT_STRATA_BASE_URL, StrataAdapter


def _sse(*events: dict[str, Any]) -> list[str]:
    return [f"data: {json.dumps(e)}" for e in events]


class _StreamContext:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.is_error = False

    async def __aenter__(self) -> _StreamContext:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b"error"


async def _stream_with(
    adapter: Any,
    lines: list[str],
    *,
    api_key: str = "",
    capture: dict[str, Any] | None = None,
) -> tuple[Any, list[str], list[str]]:
    visible: list[str] = []
    thinking: list[str] = []
    stream_ctx = _StreamContext(lines)
    with patch.object(httpx, "AsyncClient") as MockClient:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.stream = _record_stream(capture, stream_ctx)
        MockClient.return_value = mock_client
        result = await adapter.chat(
            api_key, "strata-model", [{"role": "user", "content": "hello"}], "off",
            on_delta=visible.append, on_thinking_delta=thinking.append,
        )
    return result, visible, thinking


class _GetResp:
    def __init__(self, json_data: Any, *, status_code: int = 200) -> None:
        self._data = json_data
        self.status_code = status_code
        self.text = json.dumps(json_data)

    @property
    def is_error(self) -> bool:
        return self.status_code >= 400

    def json(self) -> Any:
        return self._data


def _patched_get(*responses: Any) -> Any:
    """Patch httpx.AsyncClient().get to replay *responses* in call order."""
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: Any) -> None:
            pass

        async def get(self, url: str, **kwargs: Any) -> Any:
            calls.append((url, kwargs))
            index = len(calls) - 1
            response = responses[index] if index < len(responses) else responses[-1]
            if isinstance(response, Exception):
                raise response
            if isinstance(response, _GetResp):
                return response
            return _GetResp(response)

    return _Client, calls


def _record_stream(capture: dict[str, Any] | None, stream_ctx: _StreamContext) -> Any:
    """Return a ``client.stream`` stand-in that records the request it received."""

    def _stream(*args: Any, **kwargs: Any) -> _StreamContext:
        if capture is not None:
            capture["args"] = args
            capture["kwargs"] = kwargs
        return stream_ctx

    return _stream


def test_adapter_defaults() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    # The provider key drives error prefixes and endpoint selection, so the
    # llama.cpp base class must not leak its own name.
    assert adapter.name == "strata"
    assert adapter.base_url == "http://127.0.0.1:8080"
    assert adapter.endpoint == "/v1/chat/completions"
    assert adapter.supports_native_tools is True
    assert adapter.supports_reasoning_effort is False
    assert adapter.default_temperature is None
    # Strata is a llama.cpp-derived server: reuse its transport and normalization.
    assert isinstance(adapter, LlamaCppAdapter)
    assert isinstance(adapter, OpenAICompatibleAdapter)


def test_default_base_url_matches_strata_launch() -> None:
    assert DEFAULT_STRATA_BASE_URL == "http://127.0.0.1:8080"
    assert StrataAdapter().base_url == DEFAULT_STRATA_BASE_URL


def test_registry_registers_strata_adapter() -> None:
    registry = build_provider_registry()
    assert isinstance(registry["strata"], StrataAdapter)
    assert registry["strata"].name == "strata"
    assert registry["strata"].supports_native_tools is True
    assert "strata" in supported_provider_names()


def test_registry_base_url_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATA_BASE_URL", "http://192.0.2.10:9090")
    registry = build_provider_registry()
    assert registry["strata"].base_url == "http://192.0.2.10:9090"
    route = registry["strata"].base_url.rstrip("/") + registry["strata"].endpoint
    assert route == "http://192.0.2.10:9090/v1/chat/completions"


def test_with_base_url_returns_strata_adapter() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    changed = adapter.with_base_url("http://192.0.2.38:8089")
    assert isinstance(changed, StrataAdapter)
    assert changed.name == "strata"
    assert changed.base_url == "http://192.0.2.38:8089"
    assert changed.supports_native_tools is True


def test_models_url_and_chat_route() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    assert adapter._models_url() == "http://127.0.0.1:8080/v1/models"
    assert adapter.base_url.rstrip("/") + adapter.endpoint == "http://127.0.0.1:8080/v1/chat/completions"
    # A base configured with a /v1 suffix is normalized to the server root so
    # both the chat route and the /v1 models route keep exactly one /v1.
    suffixed = StrataAdapter("http://127.0.0.1:8080/v1")
    assert suffixed.base_url == "http://127.0.0.1:8080"
    assert suffixed._models_url() == "http://127.0.0.1:8080/v1/models"
    assert suffixed.base_url.rstrip("/") + suffixed.endpoint == "http://127.0.0.1:8080/v1/chat/completions"
    assert StrataAdapter("http://127.0.0.1:8080/v1/").base_url == "http://127.0.0.1:8080"
    assert suffixed.with_base_url("http://127.0.0.1:8080").base_url == "http://127.0.0.1:8080"


def test_payload_includes_native_tools_and_chat_template_kwargs() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    tools = [{"name": "read", "description": "Read a file", "parameters": {"type": "object", "properties": {}}}]
    messages = [{"role": "user", "content": "hi"}]
    payload = adapter._build_payload("strata-model", messages, "off", tools=tools)
    assert payload["tools"] == [{"type": "function", "function": tools[0]}]
    assert "tool_choice" not in payload
    # Strata honours the llama.cpp thinking template switch.
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert adapter._build_payload("strata-model", messages, "on")["chat_template_kwargs"] == {"enable_thinking": True}
    disabled = adapter._build_payload("strata-model", messages, "off", tools=tools, disable_tool_calls=True)
    assert disabled["tool_choice"] == "none"


def test_payload_does_not_leak_private_metadata() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    messages = [
        {"role": "assistant", "content": "calling", "_nativeToolCalls": [
            {"id": "call_1", "name": "read", "arguments": {"path": "a.txt"}},
        ]},
        {"role": "user", "content": "result", "_nativeToolCallId": "call_1"},
    ]
    payload = adapter._build_payload("strata-model", messages, "off")
    assert "_nativeToolCalls" not in repr(payload)
    assert "_nativeToolCallId" not in repr(payload)
    assert payload["messages"][0]["tool_calls"][0]["id"] == "call_1"
    assert payload["messages"][1] == {"role": "tool", "tool_call_id": "call_1", "content": "result"}


@pytest.mark.asyncio
async def test_streaming_requests_include_usage_option() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    capture: dict[str, Any] = {}
    await _stream_with(adapter, _sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}), capture=capture)
    payload = capture["kwargs"]["json"]
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_streaming_usage_from_final_usage_chunk() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    result, visible, _ = await _stream_with(adapter, _sse(
        {"choices": [{"delta": {"role": "assistant", "content": "answer"}}]},
        {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 34}},
    ))
    assert result.text == "answer"
    assert visible == ["answer"]
    assert result.usage == {"prompt_tokens": 120, "completion_tokens": 34}


@pytest.mark.asyncio
async def test_streaming_usage_falls_back_to_timings() -> None:
    """Builds that omit ``usage`` still report ``timings`` on the final chunk."""
    adapter = StrataAdapter("http://127.0.0.1:8080")
    result, _, _ = await _stream_with(adapter, _sse(
        {"choices": [{"delta": {"content": "answer"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}], "timings": {"prompt_n": 4321, "predicted_n": 17}},
    ))
    assert result.usage == {"prompt_tokens": 4321, "completion_tokens": 17}


@pytest.mark.asyncio
async def test_streaming_native_tool_calls_assembled_from_fragments() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    result, _, _ = await _stream_with(adapter, _sse(
        {"choices": [{"delta": {"role": "assistant", "tool_calls": [
            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read", "arguments": ""}},
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '{"path":'}},
        ]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '"a.txt"}'}},
        ]}, "finish_reason": "tool_calls"}]},
    ))
    assert result.had_native_tool_call is True
    assert result.native_tool_calls == [{"id": "call_1", "name": "read", "arguments": {"path": "a.txt"}}]


@pytest.mark.asyncio
async def test_streaming_reasoning_separated_from_text() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    result, visible, thinking = await _stream_with(adapter, _sse(
        {"choices": [{"delta": {"role": "assistant", "reasoning_content": "I will "}}]},
        {"choices": [{"delta": {"reasoning_content": "read the file", "content": ""}}]},
        {"choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]},
    ))
    assert result.text == "answer"
    assert result.had_thinking is True
    assert visible == ["answer"]
    assert thinking == ["I will ", "read the file"]


@pytest.mark.asyncio
async def test_optional_key_sends_bearer_only_when_present() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    assert "Authorization" not in adapter._build_headers("")
    assert adapter._build_headers("sk-strata")["Authorization"] == "Bearer sk-strata"

    capture: dict[str, Any] = {}
    await _stream_with(adapter, _sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}), capture=capture)
    assert "Authorization" not in capture["kwargs"]["headers"]

    capture = {}
    await _stream_with(
        adapter, _sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}),
        api_key="sk-strata", capture=capture,
    )
    assert capture["kwargs"]["headers"]["Authorization"] == "Bearer sk-strata"


@pytest.mark.asyncio
async def test_error_prefix_uses_strata_provider_name() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")

    class _PostResp:
        status_code = 400
        is_error = True
        text = '{"error": "bad request"}'

        def json(self) -> dict[str, Any]:
            return {"error": "bad request"}

    with patch.object(httpx, "AsyncClient") as MockClient:
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=_PostResp())
        MockClient.return_value = mock_client
        with pytest.raises(RuntimeError) as excinfo:
            await adapter.chat("", "strata-model", [{"role": "user", "content": "hi"}], "off")
    assert str(excinfo.value).startswith("strata API error 400")


@pytest.mark.asyncio
async def test_count_request_tokens_is_disabled_without_http() -> None:
    """Strata serves neither /apply-template nor /tokenize; skip the doomed requests."""
    adapter = StrataAdapter("http://127.0.0.1:8080")
    with patch.object(httpx, "AsyncClient") as MockClient:
        count = await adapter.count_request_tokens("", "strata-model", [{"role": "user", "content": "hi"}], "off")
        assert count is None
        MockClient.assert_not_called()


@pytest.mark.asyncio
async def test_context_window_from_props() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    client, calls = _patched_get({"default_generation_settings": {"n_ctx": 16384}})
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") == 16384
    assert calls[0][0] == "http://127.0.0.1:8080/props"
    assert calls[0][1]["params"] == {"model": "strata-model"}


@pytest.mark.asyncio
async def test_context_window_from_slots_when_props_is_a_router() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    client, calls = _patched_get(
        {"role": "router", "default_generation_settings": {"n_ctx": 0}},
        [{"id": 0, "model": "strata-model", "n_ctx": 32768}],
    )
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") == 32768
    assert [url for url, _ in calls] == [
        "http://127.0.0.1:8080/props",
        "http://127.0.0.1:8080/slots",
    ]


@pytest.mark.asyncio
async def test_context_window_from_strata_catalogue_fields() -> None:
    """max_model_len / context_length / max_context_length are Strata-only fields."""
    for field, value in (
        ("max_model_len", 65536),
        ("context_length", 40960),
        ("max_context_length", 8192),
    ):
        adapter = StrataAdapter("http://127.0.0.1:8080")
        client, calls = _patched_get(
            {"default_generation_settings": {"n_ctx": 0}},
            [],
            {"data": [{"id": "other-model", "max_model_len": 1}]},
            {"data": [{"id": "strata-model", field: value}]},
        )
        with patch.object(httpx, "AsyncClient", client):
            assert await adapter.get_context_window("", "strata-model") == value
        assert calls[-1][0] == "http://127.0.0.1:8080/v1/models"


@pytest.mark.asyncio
async def test_context_window_prefers_strongest_catalogue_field() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    client, _ = _patched_get(
        {"default_generation_settings": {"n_ctx": 0}},
        [],
        {"data": [{"id": "strata-model", "max_model_len": 131072, "context_length": 4096}]},
    )
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") == 131072


@pytest.mark.asyncio
async def test_context_window_ignores_other_models_and_bad_values() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    client, _ = _patched_get(
        {"default_generation_settings": {"n_ctx": 0}},
        [],
        {"data": [
            {"id": "other", "max_model_len": 999999},
            {"id": "strata-model", "max_model_len": 0, "context_length": -8, "max_context_length": True},
        ]},
    )
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") is None


@pytest.mark.asyncio
async def test_context_window_unreachable_server_yields_none() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    client, _ = _patched_get(httpx.ConnectError("boom"))
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") is None

    client, _ = _patched_get(_GetResp({"error": "nope"}, status_code=503))
    with patch.object(httpx, "AsyncClient", client):
        assert await adapter.get_context_window("", "strata-model") is None


@pytest.mark.asyncio
async def test_context_window_requires_model_id() -> None:
    adapter = StrataAdapter("http://127.0.0.1:8080")
    with patch.object(httpx, "AsyncClient") as MockClient:
        assert await adapter.get_context_window("", "") is None
        MockClient.assert_not_called()


def test_builtin_strata_model_is_registered() -> None:
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.find("strata", "strata")
    assert model is not None
    assert model.provider == "strata"
    assert model.reasoning is True
    # No hardcoded window: the served value comes from /props.
    assert model.context_window is None
    # No hardcoded URL: STRATA_BASE_URL / --strata-url and models.json win.
    assert model.base_url is None


def test_strata_available_without_api_key() -> None:
    registry = ModelRegistry.create(AuthStorage.in_memory())
    available = {m.provider for m in registry.get_available()}
    assert "strata" in available
    assert registry.requires_api_key("strata") is False


def test_strata_available_with_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATA_API_KEY", "sk-strata")
    auth = AuthStorage.in_memory()
    assert auth.env_var_for_provider("strata") == "STRATA_API_KEY"
    assert auth.get_api_key("strata") == "sk-strata"
    registry = ModelRegistry.create(auth)
    assert "strata" in {m.provider for m in registry.get_available()}


def test_strata_selects_dynamic_default_model() -> None:
    """A served model id absent from the builtin list still resolves."""
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.select_default("strata", "qwen3-coder-30b")
    assert model is not None
    assert model.provider == "strata"
    assert model.id == "qwen3-coder-30b"


def test_strata_auth_without_key_is_usable() -> None:
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.find("strata", "strata")
    assert model is not None
    result = registry.get_api_key_and_headers(model)
    assert result["ok"] is True
    assert result["apiKey"] == ""
    assert result["headers"] == {}


def test_strata_auth_with_key_is_forwarded() -> None:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("strata", "sk-strata")
    registry = ModelRegistry.create(auth)
    model = registry.find("strata", "strata")
    assert model is not None
    result = registry.get_api_key_and_headers(model)
    assert result["ok"] is True
    assert result["apiKey"] == "sk-strata"

def test_strata_payload_inlines_stored_images_as_data_urls(tmp_path) -> None:
    from one.core.attachments import store_blob

    storage = tmp_path / "blobs"
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000a49444154789c63600000020000010001"
    )
    ref = store_blob(storage, png, mime="image/png")
    ref_dict = {k: v for k, v in dataclasses.asdict(ref).items() if k != "data"}

    adapter = StrataAdapter(DEFAULT_STRATA_BASE_URL)
    payload = adapter._build_payload(
        "strata-vision",
        [{"role": "user", "content": "what is in the image?"}],
        "off",
        images=[ref_dict],
        storage_dir=str(storage),
    )

    parts = payload["messages"][-1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url"]
    assert parts[0]["text"] == "what is in the image?"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_strata_image_capability_follows_models_json(tmp_path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            {
                "providers": {
                    "strata": [
                        {
                            "id": "strata-vision",
                            "url": DEFAULT_STRATA_BASE_URL,
                            "inputImage": True,
                            "contextWindow": 32768,
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    registry = ModelRegistry.create(
        AuthStorage(str(tmp_path / "auth.json")), models_path=str(models_path)
    )
    assert registry.resolve("strata", "strata-vision", allow_dynamic=True).input_image is True
    # The builtin entry stays text-only: vision is a served-model property.
    assert registry.resolve("strata", "strata", allow_dynamic=True).input_image is False
