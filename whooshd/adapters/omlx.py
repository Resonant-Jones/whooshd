"""Optional, externally owned oMLX runtime lane.

Whoosh'd admits and routes requests; oMLX owns model execution, batching,
memory management and physical cache state. This pilot binds one exact
model ID to an operator-configured loopback endpoint.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager
import os
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from whooshd.config import get_runtime_acquire_timeout_seconds
from whooshd.contracts import (
    ChatCompletionRequest, ChatMessage, GenerateResponse, ResponseRuntimeInfo,
    RuntimeHealth, RuntimeHealthState, RuntimeKind, RuntimeModel, TokenUsage,
)
from whooshd.http_forwarding import (
    RuntimeBadRequest, RuntimeModelNotFound, RuntimeOverloaded,
    RuntimeUnavailable, RuntimeUpstreamError, RuntimeWarming,
    forward_non_streaming, forward_streaming,
)


class OmlxAdapter:
    name = "omlx"
    kind = RuntimeKind.OMLX.value
    supports_streaming = True

    def __init__(self, *, server_url=None, model=None, api_key=None,
                 max_concurrent=None, allow_lifecycle=None):
        url = server_url or os.environ.get("WHOOSHD_OMLX_SERVER_URL", "")
        self._model = model or os.environ.get("WHOOSHD_OMLX_MODEL", "")
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
                or not parsed.port or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError("oMLX requires an explicit loopback HTTP server URL with a port")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self._model):
            raise ValueError("oMLX requires an exact local model ID")
        self._url = url.rstrip("/")
        key = api_key if api_key is not None else os.environ.get("WHOOSHD_OMLX_API_KEY")
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._max_concurrent = int(max_concurrent if max_concurrent is not None else
                                   os.environ.get("WHOOSHD_OMLX_MAX_CONCURRENT_REQUESTS", "1"))
        if self._max_concurrent < 1:
            raise ValueError("oMLX concurrency must be positive")
        self._slots = asyncio.Semaphore(self._max_concurrent)
        self._allow_lifecycle = (allow_lifecycle if allow_lifecycle is not None else
                                 os.environ.get("WHOOSHD_OMLX_ALLOW_LIFECYCLE", "").lower()
                                 in {"1", "true", "yes"})
        self._loaded = False

    @property
    def max_concurrent_requests(self):
        return self._max_concurrent

    def model_id(self):
        return self._model

    def is_loaded(self):
        # Last observed state; health and inventory refresh it from oMLX.
        return self._loaded

    async def _status(self):
        self._loaded = False
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                response = await client.get(
                    self._url + "/v1/models/status", headers=self._headers
                )
                response.raise_for_status()
                payload = response.json()
            models = payload.get("models")
            if not isinstance(models, list):
                raise ValueError("Invalid model inventory")
            entry = next((m for m in models if isinstance(m, dict)
                          and m.get("id") == self._model), None)
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise RuntimeUnavailable("oMLX model status is unavailable") from exc
        if entry is None:
            raise RuntimeModelNotFound("Configured oMLX model is not discovered")
        if entry.get("model_type") not in {"llm", "vlm"}:
            raise RuntimeBadRequest("Configured oMLX model is not a chat model")
        self._loaded = entry.get("loaded") is True and entry.get("is_loading") is not True
        return entry

    async def health(self):
        try:
            entry = await self._status()
            state = (RuntimeHealthState.MODEL_WARMING if entry.get("is_loading") is True
                     else RuntimeHealthState.READY if self._loaded
                     else RuntimeHealthState.RUNTIME_AVAILABLE)
            detail = None
        except RuntimeModelNotFound:
            state, detail = RuntimeHealthState.DEGRADED, "configured model not discovered"
        except RuntimeBadRequest:
            state, detail = RuntimeHealthState.DEGRADED, "configured model is not a chat model"
        except RuntimeUnavailable:
            state, detail = RuntimeHealthState.OFFLINE, "model status unavailable"
        return RuntimeHealth(kind=self.kind, enabled=True, state=state,
                             configured_model=self._model,
                             active_model=self._model if self._loaded else None,
                             detail=detail)

    async def list_models(self):
        try:
            entry = await self._status()
        except (RuntimeUnavailable, RuntimeModelNotFound, RuntimeBadRequest):
            return []
        context = entry.get("max_context_window")
        return [RuntimeModel(
            id=self._model, display_name=self._model, runtime=self.kind,
            format="mlx", loaded=self._loaded,
            context_window=context if isinstance(context, int) and context > 0 else None,
            state="ready" if self._loaded else
                  "model_warming" if entry.get("is_loading") is True else "unloaded",
        )]

    @asynccontextmanager
    async def _slot(self):
        try:
            await asyncio.wait_for(self._slots.acquire(),
                                   timeout=get_runtime_acquire_timeout_seconds())
        except asyncio.TimeoutError as exc:
            raise RuntimeOverloaded("oMLX lane at capacity") from exc
        try:
            yield
        finally:
            self._slots.release()

    async def _lifecycle(self, action):
        if not self._allow_lifecycle:
            raise RuntimeUnavailable("oMLX lifecycle is externally managed")
        async with self._slot():
            entry = await self._status()
            if entry.get("is_loading") is True:
                raise RuntimeWarming("oMLX model is loading")
            if (action == "load" and self._loaded) or (action == "unload" and not self._loaded):
                return
            try:
                async with httpx.AsyncClient(timeout=300, trust_env=False) as client:
                    response = await client.post(
                        f"{self._url}/v1/models/{self._model}/{action}",
                        headers=self._headers,
                    )
                    response.raise_for_status()
                    if response.status_code not in {200, 202}:
                        raise RuntimeUnavailable("oMLX lifecycle transition was not accepted")
            except httpx.HTTPError as exc:
                raise RuntimeUnavailable("oMLX lifecycle transition failed") from exc
            deadline = time.monotonic() + 30
            while True:
                entry = await self._status()
                if (entry.get("loaded") is (action == "load")
                        and entry.get("is_loading") is not True):
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeUnavailable("oMLX lifecycle transition not confirmed")
                await asyncio.sleep(0.2)

    async def warmup(self):
        await self._lifecycle("load")

    async def unload(self):
        await self._lifecycle("unload")

    async def _check_request(self, request):
        if request.model != self._model:
            raise RuntimeModelNotFound("Request does not match configured oMLX model")
        if any(not isinstance(message.content, str) for message in request.messages):
            raise RuntimeBadRequest("oMLX pilot supports text messages only")
        if any(
            getattr(request, field, None) is not None
            for field in ("tools", "tool_choice", "parallel_tool_calls",
                          "response_format", "reasoning_effort", "logprobs",
                          "top_logprobs", "logit_bias")
        ) or any(message.role == "tool" or message.tool_calls or message.tool_call_id
                 for message in request.messages):
            raise RuntimeBadRequest("oMLX pilot does not qualify tools, structured output, or reasoning controls")
        entry = await self._status()
        if entry.get("is_loading") is True:
            raise RuntimeWarming("oMLX model is loading")

    async def chat_completion(self, request, context=None):
        async with self._slot():
            await self._check_request(request)
            result = await forward_non_streaming(
                self._url, request, timeout=300, headers=self._headers,
                adapter_kind=self.kind,
            )
            if result.model != self._model:
                raise RuntimeUpstreamError("oMLX returned a different model ID")
            # Refresh observed lifecycle on the next health or inventory probe.
            return result

    async def chat_completion_stream(self, request, context=None):
        async with self._slot():
            await self._check_request(request)
            async with aclosing(forward_streaming(
                self._url, request, timeout=300, headers=self._headers,
                adapter_kind=self.kind,
                cancellation_token=context.cancellation_token if context else None,
            )) as upstream:
                async for chunk in upstream:
                    if chunk.model != self._model:
                        raise RuntimeUpstreamError("oMLX returned a different model ID")
                    yield chunk

    async def generate(self, request):
        start = time.monotonic()
        response = await self.chat_completion(ChatCompletionRequest(
            model=request.model_id or self._model,
            messages=[ChatMessage(role="user", content=request.prompt)],
            max_tokens=request.max_tokens, temperature=request.temperature,
            top_p=request.top_p, stop=request.stop, stream=False,
        ))
        choice = response.choices[0]
        return GenerateResponse(
            request_id=request.request_id or str(uuid4()), model_id=response.model,
            text=choice.message.content, finish_reason=choice.finish_reason,
            usage=TokenUsage(**response.usage.model_dump()) if response.usage else TokenUsage(),
            runtime=ResponseRuntimeInfo(adapter=self.name,
                                        elapsed_ms=(time.monotonic() - start) * 1000),
        )
