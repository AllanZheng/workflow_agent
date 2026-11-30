"""FlowAgent 托管文本模型协议注册表。"""

from .claude_messages import ClaudeMessages
from .gemini import Gemini
from .openai_chat import OpenAIChat
from .types import TextConnection, TextEvent, TextRequest, TextResult

_PROTOCOLS = {"openai_chat": OpenAIChat, "claude_messages": ClaudeMessages, "gemini": Gemini}
TEXT_PROTOCOLS = frozenset(_PROTOCOLS)

__all__ = ["TEXT_PROTOCOLS", "TextConnection", "TextEvent", "TextRequest", "TextResult", "model_protocol"]


def model_protocol(protocol, client):
    return _PROTOCOLS[protocol](client)
