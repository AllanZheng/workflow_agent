"""托管工具调用协议。整轮校验通过后才提交一次 ModelEvent。"""

from __future__ import annotations

import logging
import re
import time

import httpx

from flowagent.clients.text_protocols.openai_chat import OpenAIChat
from flowagent.clients.text_protocols.types import json_object, sse_frames, upstream_error, usage_fields
from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, ModelEvent
from flowagent.core.diagnostics import safe_stack
from flowagent.core.tool_schema import strict_object

LOGGER = logging.getLogger(__name__)


class _Turn:
    """只处理一个候选，工具按 index 聚合，直到结束标记和用量尾包均已收齐。"""

    def __init__(self):
        """同步响应和 SSE 使用同一套提交校验。"""
        self.text: list[str] = []
        self.calls: dict[int, dict] = {}
        self.finish = self.model = None
        self.usage = {}

    def _merge_call(self, part, index, *, full, terminal):
        """绑定每个槽的 ID 与名称，仅明确的完整快照可以覆盖相同的已收齐参数。"""
        if type(index) is not int or index < 0 or part.get("type", "function") != "function":
            raise ValueError("invalid_call_index_or_type")
        fn = json_object(part.get("function", {}))
        slot = self.calls.setdefault(index, {"id": None, "name": None, "arguments": ""})
        key, name, fragment = part.get("id"), fn.get("name"), fn.get("arguments", "")
        if full and (not key or not name or not fragment):
            raise ValueError("incomplete_tool_snapshot")
        for field, value in (("id", key), ("name", name)):
            if value is not None:
                if not isinstance(value, str) or not value.strip() or slot[field] not in (None, value):
                    raise ValueError("conflicting_tool_identity")
                slot[field] = value
        if not isinstance(fragment, str):
            raise ValueError("invalid_tool_arguments")
        if full or (terminal and key and name and fragment == slot["arguments"]):
            if slot["arguments"] and slot["arguments"] != fragment:
                raise ValueError("conflicting_tool_snapshot")
            slot["arguments"] = fragment
        else:
            slot["arguments"] += fragment

    def accept(self, data, *, streaming):
        """使用量尾包更新统计，拒绝混选、结束后追加和相互冲突的响应。"""
        reported = data.get("model")
        if reported is not None:
            if (not isinstance(reported, str) or not re.fullmatch(r"[\w./:@+-]{1,200}", reported)
                    or self.model not in (None, reported)):
                raise ValueError("conflicting_model")
            self.model = reported
        self.usage.update(usage_fields(data.get("usage"), "prompt_tokens", "completion_tokens", "total_tokens"))
        choices = data.get("choices")
        if streaming and not choices and isinstance(data.get("usage"), dict):
            return
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("invalid_choice_count")
        choice = json_object(choices[0])
        full = not streaming or "message" in choice
        index = choice.get("index", 0)
        if type(index) is not int or index != 0 or ("message" in choice and "delta" in choice):
            raise ValueError("ambiguous_choice")
        message = json_object(choice.get("message") if full else choice.get("delta", {}))
        finish = choice.get("finish_reason")
        if finish is not None and finish not in ("tool_calls", "stop"):
            self.finish = finish if finish in ("length", "content_filter", "max_tokens", "refusal") else None
            if streaming and self.finish:
                # 结束原因已使本轮不可提交，仍允许收齐独立的用量尾包。
                return
            raise ValueError("invalid_finish_reason")
        if self.finish is not None and finish != self.finish:
            raise ValueError("conflicting_finish")
        text = message.get("content")
        if text is not None and not isinstance(text, str):
            raise ValueError("invalid_tool_text")
        if text:
            if self.finish is not None or (full and self.text):
                if "".join(self.text) != text:
                    raise ValueError("conflicting_text_snapshot")
            else:
                self.text.append(text)
        calls = message.get("tool_calls")
        if full and self.calls and not calls:
            raise ValueError("missing_tool_snapshot")
        if calls is not None:
            if not isinstance(calls, list):
                raise ValueError("invalid_tool_calls")
            indices = set()
            for position, part in enumerate(calls):
                index = json_object(part).get("index", position if full else None)
                if type(index) is not int or index in indices:
                    raise ValueError("invalid_tool_index")
                indices.add(index)
                if self.finish is not None:
                    previous = self.calls.get(index)
                    fn = json_object(part.get("function"))
                    if not previous or previous != {"id": part.get("id"), "name": fn.get("name"),
                                                    "arguments": fn.get("arguments")}:
                        raise ValueError("additional_call_after_finish")
                self._merge_call(part, index, full=full, terminal=finish == "tool_calls")
            if full and indices != self.calls.keys():
                raise ValueError("incomplete_snapshot")
        self.finish = finish

    def metadata(self):
        """异常也保留实际模型、用量和原始结束原因，绝不附上未核验正文。"""
        return ModelEvent(kind="completed", actual_model=self.model, usage=self.usage or None,
                          raw_finish_reason=self.finish, finish_reason=self.finish)

    def complete(self) -> ModelEvent:
        """校验完整 JSON 对象和唯一 ID，不能提交半批参数。"""
        event = self.metadata()
        event.text = "".join(self.text)
        if self.calls:
            if self.finish != "tool_calls" or sorted(self.calls) != list(range(len(self.calls))):
                raise ValueError("invalid_tool_finish")
            seen = set()
            event.tool_calls = []
            for index in range(len(self.calls)):
                item = self.calls[index]
                if not item["id"] or item["id"] in seen or not item["name"]:
                    raise ValueError("missing_or_duplicate_tool_identity")
                strict_object(item["arguments"])
                seen.add(item["id"])
                event.tool_calls.append(item)
        elif self.finish != "stop" or not event.text.strip():
            raise ValueError("missing_final_answer")
        return event


def _upstream_failure(reason, turn):
    """身份、上下文和传输故障分别映射成内核稳定错误。"""
    code = {
        "authentication_error": ErrorCode.AUTHORIZATION_DENIED,
        "permission_error": ErrorCode.AUTHORIZATION_DENIED,
        "upstream_http_401": ErrorCode.AUTHORIZATION_DENIED,
        "upstream_http_403": ErrorCode.AUTHORIZATION_DENIED,
        "context_limit_exceeded": ErrorCode.CONTEXT_LIMIT_EXCEEDED,
        "upstream_timeout": ErrorCode.MODEL_TIMEOUT,
        "invalid_tool_stream": ErrorCode.MODEL_INVALID_RESPONSE,
    }.get(reason, ErrorCode.MODEL_UPSTREAM_ERROR)
    return FlowAgentCoreError(code, reason, upstream_code=reason, model_event=turn.metadata())


class ManagedToolModel:
    """每个 Run 独占 HTTP 客户端，模型密钥不随目录、查询或重定向传播。"""

    def __init__(self, connection, *, streaming: bool, run_id="", transport=None):
        """模型的网络模式由原始托管入口决定，记账仅由 RunContext 完成。"""
        if connection.protocol != "openai_chat":
            raise ValueError("tool_model_unsupported")
        self.connection = connection
        self._streaming = streaming
        self._run_id = run_id
        self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False, transport=transport)
        self._protocol = OpenAIChat(self._client)

    async def aclose(self):
        """释放该 Run 的模型连接池。"""
        await self._client.aclose()

    async def complete(self, messages, tools, limits):
        """同步请求只使用完整消息接口。"""
        return await self._send(messages, tools, limits, streaming=False)

    async def stream(self, messages, tools, limits):
        """统一循环只收到一个 completed，工具轮草稿不发送给前端。"""
        yield await self._send(messages, tools, limits, streaming=self._streaming)

    def _check_echo(self, turn):
        """检测拼接后才完整出现的密钥，拒绝整条结果及可能含敏感值的元数据。"""
        key = self.connection.api_key
        if not key:
            return
        fields = [turn.model, turn.finish, "".join(turn.text)]
        fields.extend(value for call in turn.calls.values() for value in call.values())
        if any(value and (key == value or (len(key) >= 4 and key in value)) for value in fields):
            turn.model = turn.finish = None
            raise _upstream_failure("invalid_tool_stream", turn)

    async def _send(self, messages, tools, limits, *, streaming):
        """严格收齐结束标志，网络故障不在客户端重试。"""
        conn, protocol = self.connection, self._protocol
        body = protocol.message_body(conn, messages, streaming)
        # 关闭推理的工具聊天需逐字复制本轮来源。其余连接不额外指定采样选项。
        if body.get("reasoning_effort") == "none":
            body["temperature"] = 0
        if tools:
            body["tools"] = tools
        if streaming:
            body["stream_options"] = {"include_usage": True}
        url = protocol.url(conn, protocol.operation(conn, streaming))
        turn, start = _Turn(), time.monotonic()
        try:
            async with self._client.stream(
                "POST", url, headers=protocol.headers(conn), json=body,
                timeout=float((limits or {}).get("timeout_ms", 60_000)) / 1000,
            ) as response:
                if not response.is_success:
                    raise _upstream_failure(await protocol.http_error(response), turn)
                if streaming:
                    async for event, raw in sse_frames(response):
                        if event == "error" and raw == "[DONE]":
                            raise ValueError("error_marker")
                        if raw == "[DONE]":
                            break
                        data = strict_object(raw)
                        if "error" in data or event == "error":
                            raise _upstream_failure(upstream_error(data), turn)
                        turn.accept(data, streaming=True)
                    else:
                        raise ValueError("missing_done")
                else:
                    data = strict_object(await response.aread())
                    if "error" in data:
                        raise _upstream_failure(upstream_error(data), turn)
                    turn.accept(data, streaming=False)
                self._check_echo(turn)
                return turn.complete()
        except (FlowAgentCoreError, httpx.HTTPError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            self._check_echo(turn)
            if isinstance(exc, FlowAgentCoreError):
                error = exc
            elif isinstance(exc, httpx.TimeoutException):
                error = _upstream_failure("upstream_timeout", turn)
            elif isinstance(exc, httpx.HTTPError):
                error = _upstream_failure("upstream_connection_error", turn)
            else:
                error = _upstream_failure("invalid_tool_stream", turn)
            LOGGER.warning("model failure run=%s code=%s elapsed_ms=%.1f\n%s", self._run_id,
                           error.upstream_code, (time.monotonic() - start) * 1000, safe_stack(exc))
            raise error from None
