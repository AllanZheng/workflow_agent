"""Claude Messages 的请求构造及文本块流。"""

from .types import Packet, Protocol, text_value, usage_fields


def usage(data):
    return usage_fields(data, "input_tokens", "output_tokens")


class ClaudeMessages(Protocol):
    def headers(self, connection):
        headers = {"anthropic-version": "2023-06-01"}
        if connection.auth_mode == "api_key":
            headers["x-api-key"] = connection.api_key
        return headers

    def operation(self, connection, streaming):
        return "messages"

    def body(self, request, streaming):
        conn = request.connection
        body = {"model": conn.model, "messages": request.messages(), "stream": streaming,
                "max_tokens": conn.output_token_limit}
        if request.system:
            body["system"] = request.system
        return body


    def completion(self, data):
        text = "".join(text_value(block.get("text")) for block in data.get("content", []) if block.get("type") == "text")
        return Packet(text, data.get("stop_reason"), data.get("model"), usage(data.get("usage")))

    def chunk(self, data, event):
        kind = data.get("type", event)
        if kind == "message_start":
            message = data.get("message") or {}
            return Packet(model=message.get("model"), usage=usage(message.get("usage")))
        if kind == "content_block_delta":
            delta = data.get("delta") or {}
            return Packet(text_value(delta.get("text")) if delta.get("type") == "text_delta" else "")
        if kind == "content_block_start":
            block = data.get("content_block") or {}
            return Packet(text_value(block.get("text")) if block.get("type") == "text" else "")
        if kind == "message_delta":
            return Packet(finish=(data.get("delta") or {}).get("stop_reason"), usage=usage(data.get("usage")))
        # stop_reason 帧可能已收到，但只有 message_stop 确认完整交付。
        return Packet(terminal=kind == "message_stop")
