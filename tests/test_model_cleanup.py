"""RG-02：每次运行创建的模型连接须在原事件循环结束前关闭。"""

import asyncio
from unittest.mock import AsyncMock

import openai
import pytest
from fastapi.testclient import TestClient

from flowagent.app import build_platform_service, build_runner
from flowagent.clients.model import OpenAICompatibleModel
from flowagent.core.contracts import RunInput, Status
from tests.test_managed_config_v3 import _envelope
from tests.test_platform_v3_adapter import _FakeChatTransport, _final_chunk, _text_chunk


@pytest.fixture
def owned_clients(monkeypatch):
    """跟踪 SDK 创建与释放时的事件循环，拒绝用下一个 Run 回收前一个连接。"""
    clients = []

    def create(**kwargs):
        """创建一份独立的流式 SDK 替身，关闭时登记本次循环。"""
        client = _FakeChatTransport([[_text_chunk("回答"), _final_chunk()]]).sdk
        client.created_on = asyncio.get_running_loop()
        client.closed_on = []

        async def close():
            """模拟异步连接回收。"""
            await asyncio.sleep(0)
            client.closed_on.append(asyncio.get_running_loop())

        client.close = close
        clients.append(client)
        return client

    monkeypatch.setattr(openai, "AsyncOpenAI", create)
    return clients


@pytest.mark.anyio
async def test_standalone_model_closed_by_originating_run(owned_clients):
    """进程级 Runner 在连续请求间不复用连接，退出前等到 close 完成。"""
    runner = build_runner({"model": {"base_url": "http://model.invalid/v1", "name": "test", "api_key": "test"}})
    for index in range(2):
        result = await runner.run(RunInput(workflow="chat", inputs={"message": "你好"}))
        assert result.status is Status.COMPLETED
        assert len(owned_clients) == index + 1
        assert all(client.closed_on == [client.created_on] for client in owned_clients)


def test_platform_model_closed_before_http_response(monkeypatch, owned_clients):
    """经 V3 授权层组装的模型同样在请求内释放。"""
    from flowagent.adapters.platform import context

    auth = AsyncMock(return_value={"credential_generation": 0})
    monkeypatch.setattr(context.DemoModelAuthorizer, "authorize", auth)
    with TestClient(build_platform_service()) as client:
        response = client.post("/execution-v1/respond", json=_envelope())
        assert response.status_code == 200
        assert response.json()["metadata"]["status"] == "completed"
        sdk, = owned_clients
        assert sdk.closed_on == [sdk.created_on]


@pytest.mark.anyio
async def test_rotated_clients_closed_once_and_borrowed_client_untouched(owned_clients):
    """换发凭据前的连接也需回收，调用方传入的连接仍归调用方。"""
    borrowed = _FakeChatTransport([]).sdk
    borrowed.close = AsyncMock()
    model = OpenAICompatibleModel(base_url="http://model.invalid/v1", api_key="test",
                                  model_name="test", client=borrowed)
    for key in ("first", "second"):
        model.set_api_key(key)
        model._ensure_client()
    await model.aclose()
    await model.aclose()
    borrowed.close.assert_not_awaited()
    assert len(owned_clients) == 2
    assert all(client.closed_on == [client.created_on] for client in owned_clients)
