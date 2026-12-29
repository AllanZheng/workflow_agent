"""RN / CT：托管工具聊天真实 HTTP 路由、证据、轮次和取消。"""

import asyncio
from copy import deepcopy
from contextlib import asynccontextmanager
import json
import re
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
import pytest

from flowagent.adapters.http import build_http_app
from tests.test_gap_contract import assert_one_read, contracts
from tests.test_managed_text_chat import CASES, CONFIG, envelope, frame, serve, sse


@pytest.fixture
def anyio_backend():
    """运行真实 asyncio 网络栈。"""
    return "asyncio"


pytestmark = pytest.mark.anyio
TOOL = "read_snapshot"
REF = re.compile(r"\[src_[a-zA-Z0-9_-]+\]")
SCHEMA = {"type": "object", "properties": {"snapshot_id": {"type": "string"}},
          "required": ["snapshot_id"], "additionalProperties": False}


class Upstream:
    """在网关实际收到查询时生成唯一值，模型只能从 tool 消息读到本轮数据。"""

    def __init__(self):
        """模拟同一主机上的两种服务，分别检查请求凭据。"""
        self.app = FastAPI()
        self.models, self.calls, self.values, self.lists = [], [], [], []
        self.actions = ["tool", "answer"]
        self.pause, self.at_gate, self.release = "", asyncio.Event(), asyncio.Event()
        self.empty = self.missing = self.huge = self.stable = False
        self.app.post(CASES[0]["path"])(self.model)
        self.app.post("/mcp/gateway")(self.gateway)

    async def gate(self, stage):
        """以事件屏障控制取消和尾帧时点，不靠固定延时。"""
        if self.pause == stage:
            self.at_gate.set()
            await self.release.wait()

    async def gateway(self, request: Request):
        """用工具端的真实接收数对比 Sample 返回的用量。"""
        assert request.headers.get("authorization") == "Bearer test-gateway"
        message = await request.json()
        if message["method"] == "tools/list":
            self.lists.append(message)
            await self.gate("list")
            result = {"tools": [] if self.missing else [
                {"name": TOOL, "description": "读取快照", "inputSchema": SCHEMA,
                 "annotations": {"readOnlyHint": True, "destructiveHint": False}}]}
        else:
            assert message["method"] == "tools/call"
            self.calls.append(message["params"])
            await self.gate("tool")
            value = self.values[0] if self.stable and self.values else secrets.token_hex(6)
            self.values.append(value)
            item = {"value": value, "unit": "kW", "record_id": "secret-record"}
            if self.huge:
                item["details"] = "长" * 200_000
            result = {"isError": False, "structuredContent": {"data": []} if self.empty else item}
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    async def model(self, request: Request):
        """模拟查询、正常作答、重试、缺引用和伪造来源。"""
        assert request.headers.get("authorization") == "Bearer test-model"
        body = await request.json()
        number = len(self.models)
        self.models.append(body)
        action = self.actions[number]
        await self.gate("model")
        if action == "retry":
            return JSONResponse({"error": {"message": "private-diagnostic"}}, 503)
        if action == "tool":
            fn = {"name": TOOL, "arguments": '{"snapshot_id":"S-42"}'}
            message = {"content": "内部草稿", "tool_calls": [
                {"id": f"model-{number}", "type": "function", "index": 0, "function": fn}]}
            finish = "tool_calls"
        else:
            text = "直接回答"
            if action in ("answer", "mixed", "missing"):
                content = body["messages"][-1]["content"]
                assert self.values[-1] in content and len(content) < 16500
                text = self.values[-1] + " kW"
                if action != "missing":
                    text += REF.search(content)[0]
            if action in ("forged", "mixed"):
                text += "[src_fake]"
            message, finish = {"content": text}, "stop"
        usage = {"prompt_tokens": 8, "completion_tokens": 4}
        if not body["stream"]:
            return {"model": "real-model", "usage": usage,
                    "choices": [{"message": message, "finish_reason": finish}]}

        async def frames():
            """将模型结果分离为消息、结束原因、用量和最终标记。"""
            yield frame({"model": "real-model", "choices": [{"delta": message}]})
            await self.gate("tail")
            yield frame({"choices": [{"delta": {}, "finish_reason": finish}]})
            yield frame({"choices": [], "usage": usage})
            yield frame("[DONE]")

        return StreamingResponse(frames(), media_type="text/event-stream")


@asynccontextmanager
async def harness(variant="required", *, tcp=False):
    """每个用例仅使用独立的本机网关、模型和 Runner。"""
    server = Upstream()
    async with serve(server.app) as base:
        url = base + "/mcp/gateway"
        app = build_http_app({"config_path": CONFIG, "gateway_url": url})
        body = deepcopy(envelope(CASES[0], base, deadline=10_000)) | contracts()[variant]
        body["gateway"] = {"url": url, "token": "test-gateway", "tools": [TOOL]}
        body["model_connection"].update(auth_mode="api_key", api_key="test-model", input_token_limit=32768)
        try:
            if tcp:
                async with serve(app) as endpoint, httpx.AsyncClient(base_url=endpoint, trust_env=False) as client:
                    yield server, client, body
            else:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://flow",
                                             trust_env=False) as client:
                    yield server, client, body
        finally:
            server.release.set()


@pytest.mark.parametrize("variant", ["required", "auto"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_real_http_round_trip_and_receipt(variant, streaming):
    """首轮模型不知道值，第二轮仅通过匹配 ID 的 tool 回填得到数据。"""
    async with harness(variant, tcp=True) as (server, client, body):
        health = (await client.get("/health")).json()
        assert health["tool_chat_versions"] == ["gap-tool-chat-v1"]
        assert health["tool_chat_protocols"] == ["openai_chat"] and health["fallback_owner"] == "caller"
        response = await client.post("/runs/stream" if streaming else "/runs", json=body)
        assert response.status_code == 200
        if streaming:
            events = [event async for event in sse(response)]
            assert [e["seq"] for e in events] == list(range(len(events)))
            final, = [e["data"]["result"] for e in events if e["kind"] == "run.finished"]
            assert "".join(e["data"]["text"] for e in events if e["kind"] == "text.delta") == final["reply"]
        else:
            final = response.json()
        assert_one_read(final)
        assert final["actual_model"] == "real-model" and final["raw_finish_reason"] == "stop"
        assert final["usage"]["tokens_in"] == 16 and final["usage"]["tokens_out"] == 8
        assert final["tool_chat"]["rounds"] == 2 and final["tool_chat"]["policy"] == variant
        assert final["skill_receipts"] == (contracts()["result"]["skill_receipts"] if variant == "required" else [])
        first, second = server.models
        assert len(first["messages"]) == 4 and len(second["messages"]) == 6
        assert first["stream"] == second["stream"] == streaming
        assert server.values[0] not in json.dumps(first) and server.values[0] in final["reply"]
        assert second["messages"][-1]["tool_call_id"] == second["messages"][-2]["tool_calls"][0]["id"] == "model-0"
        assert server.calls[0]["_meta"]["gap/toolCallId"] == final["tool_calls"][0]["call_ref"] != "model-0"
        assert server.calls[0]["arguments"] == {"snapshot_id": "S-42"}
        receipt = (await client.get("/runs/by-correlation/test-run")).json()
        assert receipt["text"] == final["reply"] and receipt["native_id"] == final["run_id"] and receipt["exited"]
        for key in ("usage", "tool_chat", "skill_receipts", "tool_calls"):
            assert receipt[key] == final[key]
        assert not (await client.post("/runs/cancel/" + final["run_id"])).json()["cancelled"]
        assert len(server.calls) == len(server.lists) == 1
        for item in ("内部草稿", "_result", "test-model", "secret-record", "test-gateway", "arguments"):
            assert item not in response.text + str(receipt)


@pytest.mark.parametrize("kind", ["forged", "missing", "mixed", "empty", "absent"])
async def test_failed_sources_publish_nothing(kind):
    """任何来源不匹配、必查空库或未授权均不能发布草稿和候选正文。"""
    async with harness() as (server, client, body):
        server.empty, server.missing = kind == "empty", kind == "absent"
        server.actions = (["forged"] if kind == "forged" else
                          ["tool", "direct" if kind in ("empty", "absent") else kind])
        response = await client.post("/runs/stream", json=body)
        events = [event async for event in sse(response)]
        final, = [e["data"]["result"] for e in events if e["kind"] == "run.finished"]
        assert all(e["kind"] != "text.delta" for e in events) and "内部草稿" not in response.text
        assert final["status"] == "failed" and not final["reply"] and not final["recovery"]["fallback_attempted"]
        expected = {"forged": "tool_evidence_mismatch", "mixed": "tool_evidence_mismatch",
                    "absent": "tool_not_allowed"}.get(kind, "tool_evidence_missing")
        assert final["error"]["upstream_code"] == expected
        if kind == "absent":
            assert not server.models and not server.calls
        assert not (await client.get("/runs/by-correlation/test-run")).json()["text"]


@pytest.mark.parametrize("stage", ["list", "model", "tail", "tool"])
async def test_cancel_during_await_never_starts_next_request(stage):
    """屏障前查询和取消同一次执行，退出回执必须在资源回收后出现。"""
    async with harness(tcp=True) as (server, client, body):
        server.pause = stage
        task = asyncio.create_task(client.post("/runs/stream", json=body, timeout=10))
        try:
            await asyncio.wait_for(server.at_gate.wait(), 3)
            row = (await client.get("/runs/by-correlation/test-run")).json()
            assert not row["exited"]
            assert (await client.post("/runs", json=body)).status_code == 409
            assert (await client.post("/runs/cancel/" + row["native_id"])).json()["cancelled"]
        finally:
            server.release.set()
            response = await task
        events = [event async for event in sse(response)]
        final, = [e["data"]["result"] for e in events if e["kind"] == "run.finished"]
        assert final["status"] == "cancelled" and not final["reply"]
        assert not any(e["kind"] == "text.delta" for e in events)
        assert len(server.calls) == int(stage == "tool")
        assert len(server.models) == int(stage != "list")
        row = (await client.get("/runs/by-correlation/test-run")).json()
        assert row["exited"] and not row["text"]
        if stage == "tool":
            assert row["tool_calls"][0]["status"] == "unknown"


@pytest.mark.parametrize("scenario", [
    "summary", "extra_call", "model_cap", "zero_models", "zero_tools", "retry", "no_progress",
    "version_changed", "large", "long_history", "empty_auto",
])
async def test_rounds_limits_and_summary(scenario):
    """决策轮、重试和禁用工具的总结分别记录，任何分支都不得越界。"""
    async with harness("auto" if scenario == "empty_auto" else "required") as (server, client, body):
        settings = body["tool_chat"]
        expected = (2, 1, "completed")
        if scenario in ("summary", "extra_call"):
            server.actions = ["tool", "tool", "answer" if scenario == "summary" else "tool"]
            expected = (3, 2, "completed" if scenario == "summary" else "failed")
        elif scenario in ("model_cap", "zero_models"):
            settings["model_total"] = int(scenario == "model_cap")
            expected = (settings["model_total"], 0, "failed")
        elif scenario == "zero_tools":
            settings["tool_total"] = 0
            expected = (0, 0, "failed")
        elif scenario == "retry":
            server.actions = ["retry", "tool", "answer"]
            expected = (3, 1, "completed")
        elif scenario in ("no_progress", "version_changed"):
            server.stable = scenario == "no_progress"
            settings.update(max_rounds=3, model_total=4, tool_total=3)
            server.actions = ["tool", "tool", "tool", "answer"]
            expected = (3, 2, "failed") if server.stable else (4, 3, "completed")
        elif scenario == "large":
            server.huge = True
        elif scenario == "long_history":
            body["history"][0]["content"] = "长" * 60_000
            expected = (0, 0, "failed")
        elif scenario == "empty_auto":
            body.pop("gateway")
            settings["aliases"] = []
            server.actions = ["direct"]
            expected = (1, 0, "completed")
        response = await client.post("/runs", json=body)
        final = response.json()
        assert (len(server.models), len(server.calls), final.get("status")) == expected, final
        assert (final["usage"]["model_requests"], final["usage"]["mcp_attempts"]) == expected[:2]
        if scenario in ("summary", "extra_call", "version_changed", "empty_auto"):
            assert "tools" not in server.models[-1]
        if scenario == "retry":
            assert final["usage"]["model_retries"] == 1 and final["tool_chat"]["rounds"] == 2
        if scenario == "no_progress":
            assert final["error"]["code"] == "DUPLICATE_TOOL_CALL"
        if scenario in ("summary", "extra_call"):
            assert final["tool_chat"]["rounds"] == 2
        if scenario == "large":
            assert "truncated" in server.models[1]["messages"][-1]["content"]
        if final["status"] == "failed":
            assert not final["reply"] and not final["recovery"]["fallback_attempted"]


async def test_invalid_envelopes_are_rejected_before_network_io():
    """非法限制、Skill、连接和不支持的协议一律在模型及网关之前拒绝。"""
    async with harness() as (server, client, body):
        cases = [{"tool_chat": None}, {"gateway": None}, {"model_connection": None}, {"correlation_id": None},
                 {"model_connection": dict(body["model_connection"], protocol="gemini")},
                 {"gateway": dict(body["gateway"], token="bad\r\nvalue")},
                 {"gateway": dict(body["gateway"], url="http://127.0.0.1:1/mcp/gateway")}]
        for partial in [{"model_total": -1}, {"model_total": 25}, {"tool_total": 33}, {"tool_total": True},
                        {"max_rounds": 0}, {"max_rounds": 2.1}, {"aliases": [TOOL, TOOL]}, {"policy": "always"},
                        {"skill": {}}, {"mode": "chat"}, {"aliases": ["no:alias"]},
                        {"skill": dict(body["tool_chat"]["skill"], digest="x")}]:
            cases.append({"tool_chat": {**body["tool_chat"], **partial}})
        for changes in cases:
            for endpoint in ("/runs", "/runs/stream"):
                response = await client.post(endpoint, json={**body, **changes})
                assert response.status_code == 422, changes.keys()
                assert "test-model" not in response.text and "test-gateway" not in response.text
        assert not server.models and not server.lists and not server.calls


async def test_secrets_are_never_echoed_in_structural_validation_errors():
    """默认 FastAPI 验证异常也不能携带请求体中的凭据。"""
    async with harness() as (server, client, body):
        for path in ("/runs", "/runs/stream"):
            response = await client.post(path, json=[body])
            assert response.status_code == 422
            assert "test-model" not in response.text and "test-gateway" not in response.text


async def test_whitespace_key_is_invalid_before_directory_request():
    """空白凭据不能触发目录调用或 HTTP 库重试。"""
    async with harness() as (server, client, body):
        body["model_connection"]["api_key"] = "   "
        response = await client.post("/runs", json=body)
        assert response.status_code == 422 and not server.lists and not server.models


async def test_disconnect_keeps_only_dispatched_receipts():
    """真实 TCP 断开时清理执行，在关联号上保留未知调用，不生成候选文本。"""
    async with harness(tcp=True) as (server, client, body):
        server.pause = "tool"
        try:
            async with client.stream("POST", "/runs/stream", json=body) as response:
                assert response.status_code == 200
                await asyncio.wait_for(server.at_gate.wait(), 3)
            for _ in range(100):
                result = (await client.get("/runs/by-correlation/test-run")).json()
                if result["exited"]:
                    break
                await asyncio.sleep(0.02)
            assert result["exited"] and result["status"] == "canceled" and not result["text"]
            assert result["usage"]["model_requests"] == result["usage"]["mcp_attempts"] == 1
            call, = result["tool_calls"]
            assert call["status"] == "unknown" and call["call_ref"] == server.calls[0]["_meta"]["gap/toolCallId"]
        finally:
            server.release.set()
