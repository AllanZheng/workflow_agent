"""CT-01～04：冻结托管文本与显式工具协议之间的边界。"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request

from flowagent.adapters.http import build_http_app
from tests.test_managed_text_chat import CASES, CONFIG, envelope, managed, serve

FIXTURE = Path(__file__).with_name("fixtures") / "gap_tool_chat_v1.json"


def contracts():
    """每例独立读取，避免共享嵌套对象。"""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def assert_one_read(native):
    """成功查询须有工作流、实际用量和本轮引用。"""
    assert native["status"] == "completed" and native["execution_path"] == "workflow"
    assert native["usage"]["model_requests"] == 2
    assert native["usage"]["mcp_attempts"] == 1
    call, = native["tool_calls"]
    assert call["status"] == "success" and call["source_ref"] == "src_" + call["call_ref"]
    assert f"[{call['source_ref']}]" in native["reply"]


def test_contract_copies_and_default_policy():
    """独立安装可只查本库，双仓联调另核对镜像夹具。"""
    cases = contracts()
    assert set(cases) == {"legacy", "required", "auto", "result"}
    assert "tool_chat" not in cases["legacy"]
    required = cases["required"]["tool_chat"]
    assert cases["auto"]["tool_chat"] == {**{k: v for k, v in required.items() if k != "skill"}, "policy": "auto"}
    assert required["skill"] == cases["result"]["tool_chat"]["skill"]
    assert_one_read(cases["result"])
    peer = FIXTURE.parents[3] / "agents_platform/scripts/scenarios/fixtures" / FIXTURE.name
    if peer.is_file():
        assert cases == json.loads(peer.read_text(encoding="utf-8"))


@pytest.mark.parametrize("variant", ["legacy", "auto", "required"])
def test_gateway_alone_does_not_enable_tools(variant):
    """仅显式 v1 允许列目录。必查请求不可接纳模型直接返回的无来源文本。"""
    async def scenario():
        """用真实环回连接分别计数，目录不算工具调用。"""
        upstream = FastAPI()
        requests, rpc = [], []

        @upstream.post(CASES[0]["path"])
        async def model(request: Request):
            """无论是否提供工具，模型都直接回答。"""
            requests.append(await request.json())
            return CASES[0]["response"]

        @upstream.post("/mcp/gateway")
        async def gateway(request: Request):
            """使用现有 GAP 无会话目录格式。"""
            body = await request.json()
            rpc.append(body["method"])
            return {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [
                {"name": "read_snapshot", "inputSchema": {"type": "object"},
                 "annotations": {"readOnlyHint": True, "destructiveHint": False}}]}}

        async with serve(upstream) as base, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=build_http_app({
                "config_path": CONFIG, "gateway_url": base + "/mcp/gateway",
            })), base_url="http://flow", trust_env=False
        ) as client:
            body = envelope(CASES[0], base) | contracts()[variant]
            body["gateway"] = {"url": base + "/mcp/gateway", "tools": ["read_snapshot"], "token": "test-only"}
            response = await client.post("/runs", json=body)
            assert response.status_code == 200
            final = response.json()
        assert len(requests) == final["usage"]["model_requests"] == 1
        assert final["usage"]["mcp_attempts"] == 0
        if variant == "legacy":
            assert not rpc and "tools" not in requests[0] and "tool_chat" not in final
            assert final["reply"] == "甲乙"
        else:
            assert rpc == ["tools/list"]
            assert [t["function"]["name"] for t in requests[0]["tools"]] == ["read_snapshot"]
            if variant == "required":
                assert final["status"] == "failed" and not final["reply"]
                assert final["error"]["upstream_code"] == "tool_evidence_missing"
            else:
                assert final["reply"] == "甲乙" and final["tool_chat"]["policy"] == "auto"

    asyncio.run(scenario())


def test_explicit_unsupported_version_never_reaches_model():
    """未知协议在受理前拒绝，错误不得携带连接内容。"""
    async def scenario():
        """给出无法访问的地址，错误路径必须在外发前结束。"""
        body = envelope(CASES[0], "http://127.0.0.1:1") | contracts()["auto"]
        body["tool_chat"]["version"] = "future"
        body["gateway"] = {"url": "http://127.0.0.1:1/mcp/gateway", "tools": ["read_snapshot"], "token": "private"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=managed()), base_url="http://flow") as client:
            response = await client.post("/runs", json=body)
            assert response.status_code == 422 and "private" not in response.text
            assert (await client.get("/runs/by-correlation/test-run")).status_code == 404

    asyncio.run(scenario())
