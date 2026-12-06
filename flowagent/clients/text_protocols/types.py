"""文本模型协议的输入、终态和 SSE 基础设施。"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from urllib.parse import quote
import json
import logging
import re

import httpx

LOGGER = logging.getLogger(__name__)
OUTPUT_LIMITS = {"length", "max_tokens", "MAX_TOKENS"}
NO_TEXT_STOPS = {"content_filter", "tool_calls", "function_call", "refusal", "SAFETY", "RECITATION",
                 "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "MALFORMED_FUNCTION_CALL"}
PROVIDER_ERRORS = {"authentication_error", "permission_error", "invalid_request_error",
                   "rate_limit_error", "overloaded_error", "api_error", "not_found_error",
                   "REQUEST_TOO_LARGE", "RESOURCE_EXHAUSTED", "PERMISSION_DENIED", "UNAUTHENTICATED"}
INPUT_OVERFLOW = re.compile(
    r"prompt is too long|maximum context length|input (?:token count|length).*exceeds.*(?:maximum|limit)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TextConnection:
    protocol: str
    endpoint: str
    model: str
    auth_mode: str
    output_token_limit: int | None = None
    input_token_limit: int | None = None
    protocol_options: dict = field(default_factory=dict)
    api_key: str | None = field(default=None, repr=False)
    id: str | None = None



@dataclass(frozen=True)
class TextRequest:
    connection: TextConnection
    system: str
    history: list[dict[str, str]]
    message: str
    remaining_s: float

    def messages(self) -> list[dict[str, str]]:
        return [*self.history, {"role": "user", "content": self.message}]


@dataclass(frozen=True)
class TextResult:
    status: str
    text: str = ""
    finish_reason: str | None = None
    raw_finish_reason: str | None = None
    error_code: str | None = None
    actual_model: str | None = None
    usage: dict | None = None


@dataclass(frozen=True)
class TextEvent:
    kind: str
    text: str = ""
    result: TextResult | None = None


@dataclass
class Packet:
    text: str = ""
    finish: str | None = None
    model: str | None = None
    usage: dict = field(default_factory=dict)
    terminal: bool = False


def token_value(value):
    return value if type(value) is int and value >= 0 else None


def usage_fields(data, input_key, output_key, total_key=None):
    return {
        name: value
        for name, key in (("input_tokens", input_key), ("output_tokens", output_key), ("total_tokens", total_key))
        if (value := token_value((data or {}).get(key))) is not None
    }


def first(items):
    return (items or [{}])[0]


def text_value(value):
    return value if isinstance(value, str) else ""


def model_path(model, *, namespaced=False):
    if namespaced:
        model = model.removeprefix("models/")
    return "models/" + quote(model, safe="")


def upstream_error(data, status=None):
    error = data.get("error") or {}
    if not isinstance(error, dict):
        error = {"message": error}
    code = error.get("code") or error.get("type") or error.get("status")
    if code in ("context_length_exceeded", "context_limit_exceeded") or (
        status in (None, 400, 413, 422) and INPUT_OVERFLOW.search(text_value(error.get("message")))
    ):
        return "context_limit_exceeded"
    if isinstance(code, str) and code in PROVIDER_ERRORS:
        return code
    return f"upstream_http_{status}" if status else "upstream_stream_error"


def json_object(data):
    if not isinstance(data, dict):
        raise ValueError("模型响应必须为 JSON 对象")
    return data


async def sse_frames(response) -> AsyncIterator[tuple[str, str]]:
    """按 SSE 空行分帧，网络块和 UTF-8 字符边界由 httpx 处理。"""
    event, lines = "", []
    async for line in response.aiter_lines():
        if not line:
            if lines:
                yield event, "\n".join(lines)
            event, lines = "", []
            continue
        field_name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field_name == "data":
            lines.append(value)
        elif field_name == "event":
            event = value


class Protocol:
    eof_after_finish = False

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    def url(self, connection, path):
        return f"{connection.endpoint.rstrip('/')}/{path}"

    def metadata_path(self, connection):
        return model_path(connection.model)


    def failure(self, connection, code):
        # 上游自由文本可能含 Key 或提示词，只记录归一化原因。
        LOGGER.warning("文本模型调用失败 protocol=%s connection=%s code=%s",
                       connection.protocol, connection.id, code)
        return TextResult("failed", error_code=code)

    def result(self, connection, text, finish, model, usage):
        reason = "output_limit" if finish in OUTPUT_LIMITS else "stop"
        error = "unsupported_finish_reason" if finish in NO_TEXT_STOPS else None
        if not text.strip() and not error:
            error = "empty_output"
        if error:
            self.failure(connection, error)
        return TextResult(
            "failed" if error else "completed", text, reason, finish, error, model, usage or None,
        )

    async def complete(self, request):
        conn = request.connection
        try:
            response = await self.client.post(
                self.url(conn, self.operation(conn, False)), headers=self.headers(conn),
                json=self.body(request, False), timeout=request.remaining_s, follow_redirects=False,
            )
            if not response.is_success:
                return self.failure(conn, await self.http_error(response))
            data = json_object(response.json())
            if "error" in data:
                return self.failure(conn, upstream_error(data))
            packet = self.completion(data)
            return self.result(conn, packet.text, packet.finish, packet.model, packet.usage)
        except httpx.TimeoutException:
            return self.failure(conn, "upstream_timeout")
        except httpx.HTTPError:
            return self.failure(conn, "upstream_connection_error")
        except (ValueError, TypeError, AttributeError, IndexError):
            return self.failure(conn, "invalid_upstream_response")

    async def http_error(self, response):
        try:
            data = json_object(json.loads(await response.aread()))
        except ValueError:
            data = {}
        return upstream_error(data, response.status_code)

    async def stream(self, request):
        conn = request.connection
        parts, usage = [], {}
        finish = model = result = None
        terminal = False
        try:
            async with self.client.stream(
                "POST", self.url(conn, self.operation(conn, True)), headers=self.headers(conn),
                json=self.body(request, True), timeout=request.remaining_s, follow_redirects=False,
            ) as response:
                if not response.is_success:
                    result = self.failure(conn, await self.http_error(response))
                else:
                    async for event, raw in sse_frames(response):
                        if raw == "[DONE]" and conn.protocol == "openai_chat":
                            terminal = True
                            break
                        data = json_object(json.loads(raw))
                        if "error" in data or event == "error" or data.get("type") == "error":
                            result = self.failure(conn, upstream_error(data))
                            break
                        packet = self.chunk(data, event)
                        finish = packet.finish or finish
                        model = packet.model or model
                        usage.update(packet.usage)
                        if packet.text:
                            parts.append(packet.text)
                            yield TextEvent("delta", packet.text)
                        if packet.terminal:
                            terminal = True
                            break
        except httpx.TimeoutException:
            result = self.failure(conn, "upstream_timeout")
        except httpx.TransportError:
            result = self.failure(conn, "stream_interrupted" if parts else "upstream_connection_error")
        except (ValueError, TypeError, AttributeError, IndexError):
            result = self.failure(conn, "invalid_upstream_response")
        if result is None:
            if terminal or (self.eof_after_finish and finish):
                result = self.result(conn, "".join(parts), finish, model, usage)
            else:
                result = self.failure(conn, "stream_interrupted")
        yield TextEvent("finished", result=result)
