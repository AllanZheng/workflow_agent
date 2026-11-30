"""Gemini GenerateContent 的角色、可见 part 与 SSE 映射。"""

from .types import Packet, Protocol, model_path, text_value, usage_fields


class Gemini(Protocol):
    # Gemini 没有 [DONE]，以候选的 finishReason 确认正常 EOF。
    eof_after_finish = True

    def headers(self, connection):
        return {"x-goog-api-key": connection.api_key} if connection.auth_mode == "api_key" else {}

    def metadata_path(self, connection):
        return model_path(connection.model, namespaced=True)

    def operation(self, connection, streaming):
        method = "streamGenerateContent?alt=sse" if streaming else "generateContent"
        return f"{self.metadata_path(connection)}:{method}"

    def body(self, request, streaming):
        contents = [
            {"role": "model" if message["role"] == "assistant" else "user", "parts": [{"text": message["content"]}]}
            for message in request.messages()
        ]
        body = {"contents": contents, "generationConfig": {"maxOutputTokens": request.connection.output_token_limit}}
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        return body


    def completion(self, data):
        candidate = next((item for item in data.get("candidates", []) if item.get("index", 0) == 0), {})
        parts = (candidate.get("content") or {}).get("parts", [])
        text = "".join(text_value(part.get("text")) for part in parts if not part.get("thought"))
        return Packet(
            text, candidate.get("finishReason"), data.get("modelVersion"),
            usage_fields(data.get("usageMetadata"), "promptTokenCount", "candidatesTokenCount", "totalTokenCount"),
        )

    def chunk(self, data, event):
        return self.completion(data)
