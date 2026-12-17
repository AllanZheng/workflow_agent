"""OpenAI Chat Completions 及其兼容服务的文本映射。"""

from .types import Packet, Protocol, first, text_value, usage_fields


class OpenAIChat(Protocol):
    def headers(self, connection):
        return {"Authorization": f"Bearer {connection.api_key}"} if connection.auth_mode == "api_key" else {}

    def operation(self, connection, streaming):
        return "chat/completions"

    def body(self, request, streaming):
        conn = request.connection
        # 兼容端按版本只发送一个输出字段，避免上游拒绝重复参数。
        field = conn.protocol_options.get("output_token_field", "max_tokens")
        role = conn.protocol_options.get("system_role", "system")
        messages = request.messages()
        if request.system:
            messages.insert(0, {"role": role, "content": request.system})
        body = {"model": conn.model, "messages": messages, "stream": streaming, field: conn.output_token_limit}
        # 与工作台直连协议一致，避免推理占完兼容端的正文额度。
        if conn.protocol_options.get("reasoning_effort") == "none":
            body["reasoning_effort"] = "none"
        return body


    def completion(self, data):
        return self.parse(data, "message")

    def chunk(self, data, event):
        return self.parse(data, "delta")

    def parse(self, data, field):
        choice = first(data.get("choices"))
        return Packet(
            text_value((choice.get(field) or {}).get("content")), choice.get("finish_reason"), data.get("model"),
            usage_fields(data.get("usage"), "prompt_tokens", "completion_tokens", "total_tokens"),
        )
