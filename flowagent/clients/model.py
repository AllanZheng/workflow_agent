"""OpenAI 兼容模型客户端：chunk 聚合、usage 提取与稳定错误映射。

约束（技术方案 §5.1/§6.3）：
- SDK 自动重试关闭（max_retries=0）：恢复只有一个所有者（内核单轮恢复）。
- 不依赖 langchain；消息为 OpenAI 线格式 dict（role/content/tool_calls/tool_call_id）。
- 流式：text_delta / tool_delta 增量 + 一次 completed（完整正文、聚合工具调用、usage）。
- 可选厂商参数仅从显式配置传入；系统消息只有一条（由调用方保证）。
"""
from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
import inspect
import json
from typing import Any, AsyncIterator, Mapping

import httpx

from flowagent.clients.text_protocols import TextConnection, TextRequest, model_protocol
from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, Model, ModelEvent
from flowagent.core.stream import close_async_resource


def _map_openai_error(exc: BaseException) -> FlowAgentCoreError:
    """openai SDK 异常 → 稳定错误码；未识别异常原样抛出（保留堆栈）。"""
    try:
        import openai
    except ImportError:  # pragma: no cover - 环境缺依赖
        return FlowAgentCoreError(ErrorCode.CAPABILITY_UNAVAILABLE, f"openai sdk missing: {exc}")
    if isinstance(exc, (openai.APITimeoutError,)):
        return FlowAgentCoreError(ErrorCode.MODEL_TIMEOUT, str(exc), cause=exc)
    if isinstance(exc, (openai.APIConnectionError,)):
        return FlowAgentCoreError(ErrorCode.MODEL_UPSTREAM_ERROR, str(exc), cause=exc)
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code in (408, 429) or exc.status_code >= 500:
            return FlowAgentCoreError(ErrorCode.MODEL_UPSTREAM_ERROR, str(exc), cause=exc)
        return FlowAgentCoreError(ErrorCode.MODEL_UPSTREAM_ERROR, f"http {exc.status_code}", cause=exc)
    return FlowAgentCoreError(ErrorCode.MODEL_UPSTREAM_ERROR, f"{type(exc).__name__}: {exc}", cause=exc)


class ManagedTextModel(Model):
    """同一次托管请求的文本协议和凭据，客户端可注入 HTTP 传输。"""

    def __init__(self, connection: TextConnection, *, client: httpx.AsyncClient | None = None) -> None:
        self.connection = connection
        self._client = client

    @asynccontextmanager
    async def _protocol(self):
        if self._client is not None:
            yield model_protocol(self.connection.protocol, self._client)
        else:
            async with httpx.AsyncClient(trust_env=False) as client:
                yield model_protocol(self.connection.protocol, client)

    def _request(self, messages, tools, limits):
        if tools or not messages or messages[-1].get("role") != "user":
            raise FlowAgentCoreError(ErrorCode.INVALID_INPUT, "managed chat requires a final user message without tools")
        system = "\n\n".join(item["content"] for item in messages if item["role"] == "system")
        history = [item for item in messages[:-1] if item["role"] != "system"]
        return TextRequest(self.connection, system, history, messages[-1]["content"],
                           float((limits or {}).get("timeout_ms", 60_000)) / 1000)

    @staticmethod
    def _terminal(result):
        event = ModelEvent(kind="completed", text=result.text, usage=result.usage,
                           finish_reason=result.finish_reason, raw_finish_reason=result.raw_finish_reason,
                           actual_model=result.actual_model)
        if result.status == "completed":
            return event
        code = {
            "context_limit_exceeded": ErrorCode.CONTEXT_LIMIT_EXCEEDED,
            "upstream_timeout": ErrorCode.MODEL_TIMEOUT,
            "empty_output": ErrorCode.MODEL_INVALID_RESPONSE,
            "unsupported_finish_reason": ErrorCode.MODEL_INVALID_RESPONSE,
            "invalid_upstream_response": ErrorCode.MODEL_INVALID_RESPONSE,
        }.get(result.error_code, ErrorCode.MODEL_UPSTREAM_ERROR)
        # 仅传递稳定错误码，避免错误正文泄露请求级凭据。
        raise FlowAgentCoreError(code, result.error_code or "model upstream error",
                                 upstream_code=result.error_code, model_event=event)

    async def stream(self, messages, tools, limits=None) -> AsyncIterator[ModelEvent]:
        request = self._request(messages, tools, limits)
        async with self._protocol() as protocol, aclosing(protocol.stream(request)) as stream:
            async for event in stream:
                if event.kind == "delta":
                    yield ModelEvent(kind="text_delta", text=event.text)
                else:
                    yield self._terminal(event.result)

    async def complete(self, messages, tools, limits=None) -> ModelEvent:
        request = self._request(messages, tools, limits)
        async with self._protocol() as protocol:
            return self._terminal(await protocol.complete(request))


class OpenAICompatibleModel(Model):
    """OpenAI 兼容端点的流式客户端。"""

    records_actual_requests = True

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        temperature: float = 0.0,
        timeout_seconds: float = 60.0,
        extra_body: dict[str, Any] | None = None,
        client: Any | None = None,  # 测试注入 AsyncOpenAI 替身
        on_request: Any | None = None,
    ) -> None:
        self.base_url = base_url
        self.model_name = model_name
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self._api_key = api_key  # 请求级凭据可经 set_api_key 换发；不落日志
        self._extra_body = dict(extra_body or {})
        self._client = client
        self._owned_clients: list[Any] = []
        self._on_request = on_request

    def _ensure_client(self) -> Any:
        """按需创建 SDK，保留换发凭据前的自有连接，交由同一次 Run 释放。"""
        if self._client is None:
            from openai import AsyncOpenAI
            self._client = AsyncOpenAI(
                base_url=self.base_url, api_key=self._api_key,
                max_retries=0, timeout=self.timeout_seconds,
            )
            self._owned_clients.append(self._client)
        return self._client

    async def aclose(self) -> None:
        """在发起请求的事件循环内释放自建连接，外部注入的客户端由其所有者关闭。"""
        while self._owned_clients:
            client = self._owned_clients.pop()
            if self._client is client:
                self._client = None
            await close_async_resource(client)

    def set_api_key(self, api_key: str) -> None:
        """平台预授权换发后更新凭据；既有 client 随之重建。"""
        self._api_key = api_key
        self._client = None

    def _request_options(self, messages, tools, limits, *, streaming):
        limits = dict(limits or {})
        request: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": limits.get("temperature", self.temperature),
            "stream": streaming,
        }
        if tools:
            request["tools"] = tools
        for name in ("max_tokens", "top_p", "presence_penalty", "frequency_penalty", "stop"):
            if name in limits:
                request[name] = limits[name]
        if self._extra_body:
            request["extra_body"] = self._extra_body
        if streaming:
            request["stream_options"] = {"include_usage": True}
        return request

    def _dispatch(self, request):
        create = self._ensure_client().chat.completions.create
        if not callable(create):
            raise TypeError("model SDK chat.completions.create is not callable")
        result = create(**request)
        if not inspect.isawaitable(result) and not callable(getattr(result, "__aiter__", None)):
            raise TypeError("model SDK create did not return an awaitable or async stream")
        # 参数绑定成功后记账，网络结果可能仍未知。
        from flowagent.core.model_context import record_native_request
        record_native_request()
        if self._on_request is not None:
            self._on_request(request)
        return result

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        limits: Mapping[str, Any] | None = None,
    ) -> ModelEvent:
        """普通请求直接取得完整 SDK 响应。"""
        try:
            request = self._request_options(messages, tools, limits, streaming=False)
            response = await self._dispatch(request)
            choice = response.choices[0]
            message = choice.message
            calls = [
                {"id": call.id, "name": call.function.name, "arguments": call.function.arguments}
                for call in (getattr(message, "tool_calls", None) or [])
            ]
            return ModelEvent(
                kind="completed", text=message.content, tool_calls=calls,
                finish_reason=choice.finish_reason, actual_model=getattr(response, "model", None),
                usage=_extract_usage(getattr(response, "usage", None)),
            )
        except FlowAgentCoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - 沿用 SDK 错误映射
            raise _map_openai_error(exc) from None

    async def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        limits: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[ModelEvent]:
        """一次模型请求：增量事件 + completed。空 tools 不下发 tools 字段。"""
        request = self._request_options(messages, tools, limits, streaming=True)

        text_parts: list[str] = []
        tool_calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage: dict[str, int] | None = None
        stream = None
        iterator = None

        try:
            created = self._dispatch(request)
            stream = await created if inspect.isawaitable(created) else created
            iterator = stream.__aiter__()
            async for chunk in iterator:
                usage = getattr(chunk, "usage", None) and _extract_usage(chunk.usage) or usage
                if not getattr(chunk, "choices", None):
                    continue
                choice = chunk.choices[0]
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                piece = getattr(delta, "content", None)
                if piece:
                    text_parts.append(piece)
                    yield ModelEvent(kind="text_delta", text=piece)
                for call in getattr(delta, "tool_calls", None) or []:
                    index = call.index
                    slot = tool_calls.setdefault(index, {
                        "id": None, "name": None, "arguments": "",
                    })
                    if call.id:
                        slot["id"] = call.id
                    if call.function and call.function.name:
                        slot["name"] = call.function.name
                    if call.function and call.function.arguments:
                        slot["arguments"] += call.function.arguments
                        yield ModelEvent(kind="tool_delta", tool_calls=[dict(slot)])
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
        except FlowAgentCoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一映射为稳定错误码
            raise _map_openai_error(exc) from None
        finally:
            await close_async_resource(iterator)
            if stream is not iterator:
                await close_async_resource(stream)

        yield ModelEvent(
            kind="completed",
            text="".join(text_parts),
            tool_calls=[tool_calls[key] for key in sorted(tool_calls)],
            finish_reason=finish_reason,
            usage=usage,
        )


def _extract_usage(usage: Any) -> dict[str, int] | None:
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if prompt is None and completion is None:
        return None
    return {"input_tokens": prompt, "output_tokens": completion}


def parse_tool_call_arguments(call: dict[str, Any]) -> dict[str, Any]:
    """聚合后的 tool_call.arguments（JSON 字符串）→ dict；非法 JSON 抛 MODEL_INVALID_RESPONSE。"""
    raw = call.get("arguments")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise FlowAgentCoreError(
                ErrorCode.MODEL_INVALID_RESPONSE, f"tool arguments not json: {call.get('name')}"
            ) from exc
        if not isinstance(parsed, dict):
            raise FlowAgentCoreError(
                ErrorCode.MODEL_INVALID_RESPONSE, "tool arguments must be an object")
        return parsed
    return {}
