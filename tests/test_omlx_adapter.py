"""Qualification of the optional, exact-target oMLX HTTP lane."""

import json

import httpx
import pytest

from whooshd.adapters.omlx import OmlxAdapter
from whooshd.contracts import ChatCompletionRequest, ChatMessage, GenerateRequest
from whooshd.http_forwarding import (
    RuntimeBadRequest, RuntimeModelNotFound, RuntimeOverloaded,
    RuntimeUnavailable, RuntimeUpstreamError,
)
from whooshd.registry import (
    EngineType, ModelFormat, ModelModality, RegistryModelEntry,
    RegistryValidationError, ModelRegistryConfig, validate_registry,
)
from whooshd.routing import RuntimeRouter, ModelResolutionError

MODEL = "local-test"


def request(**kwargs):
    return ChatCompletionRequest(
        model=kwargs.pop("model", MODEL),
        messages=kwargs.pop("messages", [ChatMessage(role="user", content="ping")]),
        **kwargs,
    )


@pytest.fixture
def upstream(monkeypatch):
    state = {"loaded": False, "loading": False, "offline": False,
             "missing": False, "reply_model": MODEL, "calls": [],
             "defer_unload": False, "pending_unload_polls": 0}
    real_client = httpx.AsyncClient

    def handler(req):
        state["calls"].append(req)
        assert req.headers["authorization"] == "Bearer test-key"
        if state["offline"]:
            raise httpx.ConnectError("offline", request=req)
        if req.url.path == "/v1/models/status":
            if state["pending_unload_polls"]:
                state["pending_unload_polls"] -= 1
                if not state["pending_unload_polls"]:
                    state["loaded"] = False
            return httpx.Response(200, json={"models": [] if state["missing"] else [{
                "id": MODEL, "loaded": state["loaded"], "is_loading": state["loading"],
                "model_type": "llm", "max_context_window": 8192,
            }]})
        if req.url.path == f"/v1/models/{MODEL}/load":
            state["loaded"] = True
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == f"/v1/models/{MODEL}/unload":
            if state["defer_unload"]:
                state["pending_unload_polls"] = 2
                return httpx.Response(202, json={"status": "queued"})
            state["loaded"] = False
            return httpx.Response(200, json={"status": "ok"})
        assert req.url.path == "/v1/chat/completions"
        body = json.loads(req.content)
        assert body["model"] == MODEL
        assert "threadwake" not in body and "metadata" not in body
        state["loaded"] = True
        if body["stream"]:
            frames = [
                {"id": "test", "created": 1, "model": state["reply_model"],
                 "choices": [{"index": 0, "delta": {"content": "pong"}}]},
                {"id": "test", "created": 1, "model": state["reply_model"],
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            return httpx.Response(200, text="".join(
                "data: " + json.dumps(frame) + "\n\n" for frame in frames
            ) + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={
            "id": "test", "created": 1, "model": state["reply_model"],
            "choices": [{"message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        })

    def factory(**kwargs):
        assert kwargs.get("trust_env") is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return state


def adapter(**kwargs):
    return OmlxAdapter(server_url="http://127.0.0.1:8083", model=MODEL,
                       api_key="test-key", **kwargs)


@pytest.mark.parametrize("url", [
    "https://example.com:443", "http://192.168.1.1:8083", "http://127.0.0.1:8083/v1",
    "http://u:p@127.0.0.1:8083", "http://127.0.0.1:8083?x=1",
])
def test_reject_non_loopback_or_ambiguous_urls(url):
    with pytest.raises(ValueError):
        OmlxAdapter(server_url=url, model=MODEL)


@pytest.mark.asyncio
async def test_health_inventory_and_external_lifecycle(upstream):
    lane = adapter(allow_lifecycle=False)
    assert (await lane.health()).state.value == "runtime_available"
    assert (await lane.list_models())[0].loaded is False
    upstream["loaded"] = True
    assert (await lane.health()).state.value == "ready"
    assert (await lane.list_models())[0].context_window == 8192
    with pytest.raises(RuntimeUnavailable):
        await lane.unload()
    assert not any(req.method == "POST" for req in upstream["calls"])
    upstream["offline"] = True
    assert (await lane.health()).state.value == "offline"
    assert not lane.is_loaded()
    assert await lane.list_models() == []


@pytest.mark.asyncio
async def test_opt_in_lifecycle(upstream):
    lane = adapter(allow_lifecycle=True)
    await lane.warmup()
    assert lane.is_loaded()
    await lane.unload()
    assert not lane.is_loaded()
    assert [r.url.path for r in upstream["calls"] if r.method == "POST"] == [
        f"/v1/models/{MODEL}/load", f"/v1/models/{MODEL}/unload",
    ]


@pytest.mark.asyncio
async def test_queued_unload_waits_for_confirmation(upstream):
    upstream["loaded"] = True
    upstream["defer_unload"] = True
    lane = adapter(allow_lifecycle=True)
    await lane.unload()
    assert not lane.is_loaded()
    assert not upstream["loaded"]
    assert sum(r.url.path == "/v1/models/status" for r in upstream["calls"]) == 3


@pytest.mark.asyncio
async def test_chat_stream_generate_and_exact_model(upstream):
    lane = adapter()
    result = await lane.chat_completion(request(metadata={"private": "do not forward"}))
    assert result.choices[0].message.content == "pong"
    chunks = [c async for c in lane.chat_completion_stream(request(stream=True))]
    assert chunks[0].choices[0].delta.content == "pong"
    assert chunks[-1].choices[0].finish_reason == "stop"
    generated = await lane.generate(GenerateRequest(prompt="ping", model_id=MODEL))
    assert generated.text == "pong"
    assert generated.runtime.adapter == "omlx"
    with pytest.raises(RuntimeModelNotFound):
        await lane.chat_completion(request(model="other"))
    with pytest.raises(RuntimeBadRequest):
        await lane.chat_completion(request(messages=[
            ChatMessage(role="user", content=[{"type": "text", "text": "ping"}]),
        ]))
    upstream["reply_model"] = "wrong-model"
    with pytest.raises(RuntimeUpstreamError):
        await lane.chat_completion(request())
    with pytest.raises(RuntimeUpstreamError):
        async for _ in lane.chat_completion_stream(request(stream=True)):
            pass
    upstream["reply_model"] = MODEL
    assert (await lane.chat_completion(request())).model == MODEL


@pytest.mark.asyncio
async def test_slot_released_on_stream_close(upstream, monkeypatch):
    monkeypatch.setenv("WHOOSHD_RUNTIME_ACQUIRE_TIMEOUT_SECONDS", "0.01")
    lane = adapter(max_concurrent=1)
    stream = lane.chat_completion_stream(request(stream=True))
    assert (await anext(stream)).model == MODEL
    with pytest.raises(RuntimeOverloaded):
        await lane.chat_completion(request())
    await stream.aclose()
    assert (await lane.chat_completion(request())).model == MODEL


@pytest.mark.asyncio
async def test_missing_model_fails_closed(upstream):
    lane = adapter()
    upstream["missing"] = True
    assert (await lane.health()).state.value == "degraded"
    with pytest.raises(RuntimeModelNotFound):
        await lane.chat_completion(request())
    assert not any(req.method == "POST" for req in upstream["calls"])


@pytest.mark.asyncio
async def test_unqualified_tool_and_reasoning_controls_are_rejected(upstream):
    lane = adapter()
    for req in (request(tools=[{"type": "function", "function": {"name": "test"}}]),
                request(reasoning_effort="high"),
                request(response_format={"type": "json_object"})):
        with pytest.raises(RuntimeBadRequest):
            await lane.chat_completion(req)
    assert not upstream["calls"]


@pytest.mark.asyncio
async def test_explicit_registry_routes_only_exact_omlx_target(monkeypatch, tmp_path):
    from whooshd.runtime import get_runtime

    entry = RegistryModelEntry(display_name=MODEL, engine=EngineType.OMLX,
                               format=ModelFormat.MLX, path=MODEL)
    registry = ModelRegistryConfig(models={MODEL: entry, "wrong": entry})
    validate_registry(registry)
    monkeypatch.setenv("WHOOSHD_MODEL_REGISTRY_PATH", str(tmp_path / "registry.yaml"))
    monkeypatch.setattr(get_runtime(), "_registry", registry)
    router = RuntimeRouter()
    lane = adapter(max_concurrent=1)
    router.register(lane)
    resolution = await router.resolve_model_runtime(MODEL)
    assert resolution.adapter is lane
    assert resolution.execution_mode == "external_sidecar"
    assert resolution.lane_max_concurrent == 1
    assert resolution.provenance().runtime_kind == "omlx"
    for model in ("wrong", "unknown"):
        with pytest.raises(ModelResolutionError):
            await router.resolve_model_runtime(model)
    with pytest.raises(RegistryValidationError):
        validate_registry(ModelRegistryConfig(models={MODEL: entry.model_copy(
            update={"modalities": [ModelModality.EMBEDDING]}
        )}))
