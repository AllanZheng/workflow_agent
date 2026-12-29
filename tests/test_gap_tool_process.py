"""OA-04/05、RN-01/02/05～07：从独立 Sample 进程核对 HTTP 流、派发、取消和回读。"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from fastapi import Request
import httpx
import pytest

from tests.test_gap_contract import assert_one_read, contracts
from tests.test_managed_text_chat import CASES, CONFIG, envelope, frame, serve, sse
from tests.test_managed_tool_chat import REF, TOOL, Upstream

pytestmark = [pytest.mark.process, pytest.mark.anyio]
ROOT = Path(__file__).resolve().parents[1]
PROFILE = CONFIG.relative_to(ROOT)
LOOKUP = "/runs/by-correlation/test-run"


@pytest.fixture
def anyio_backend():
    """在父进程的 asyncio 循环内运行上游和 HTTP 客户端。"""
    return "asyncio"


class Probe(Upstream):
    """复用真实环回模型和网关，额外控制末帧、双项请求和历史引用。"""

    def __init__(self):
        """分别控制模型的 [DONE] 和网关的返回，避免用固定等待推断时序。"""
        super().__init__()
        self.at_tail, self.resume_tail = asyncio.Event(), asyncio.Event()
        self.tool_returned = asyncio.Event()
        self.tail_mode = None
        self.batch = False
        self.previous_source = None
        self.app.post("/checkpoint")(self.checkpoint)

    async def checkpoint(self):
        """只接收子进程的时序信号，不代理任何模型或工具操作。"""
        await self.gate("checkpoint")
        return {"released": True}

    async def gateway(self, request: Request):
        """确认上游实际生成了工具结果，再核验断流回执不会被迟到结果覆盖。"""
        response = await super().gateway(request)
        if self.values:
            self.tool_returned.set()
        return response

    async def model(self, request: Request):
        """保留模型请求计数和真实数据回填，只改变当前用例要验证的模型输出。"""
        response = await super().model(request)
        if self.tail_mode and len(self.models) == 1:
            frames = response.body_iterator

            async def delayed():
                """即使 finish_reason 和 usage 已到，也要等最后的 [DONE]。"""
                async for chunk in frames:
                    if chunk == frame("[DONE]"):
                        if self.tail_mode == "missing":
                            return
                        self.at_tail.set()
                        await self.resume_tail.wait()
                    yield chunk

            response.body_iterator = delayed()
        if isinstance(response, dict):
            message = response["choices"][0]["message"]
            if self.batch and "tool_calls" in message:
                second = deepcopy(message["tool_calls"][0])
                second.update(index=1, id="second")
                second["function"]["arguments"] = '{"snapshot_id":"S-43"}'
                message["tool_calls"].append(second)
            if self.previous_source and "tool_calls" not in message:
                message["content"] = REF.sub(self.previous_source, message["content"])
        return response


def _install_checkpoint(stage):
    """仅在测试子进程加等待点。恢复后继续执行原来的派发、提交和取消检查。"""
    from flowagent.core.contracts import EventKind
    from flowagent.core.runner import Runner
    from flowagent.core.tool_executor import ToolExecutor

    async def pause():
        """利用独立 HTTP 连接等待父进程确认取消结果。"""
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            (await client.post(os.environ["CHECKPOINT_URL"])).raise_for_status()

    if stage == "second":
        dispatch = ToolExecutor._dispatch

        async def before_second(self, ctx, item, loads):
            """第一项成功且已记账，第二项尚未派发。"""
            if item.model_id == "second":
                await pause()
            return await dispatch(self, ctx, item, loads)

        ToolExecutor._dispatch = before_second
    else:
        emit = Runner._emit_until_stopped

        async def around_commit(self, ctx, kind, data):
            """分别暂停在第一段发布前、终态提交前和已提交但尚未退出时。"""
            terminal = kind is EventKind.RUN_FINISHED
            if (stage == "publish" and kind is EventKind.TEXT_DELTA) or (stage == "commit" and terminal):
                await pause()
            await emit(self, ctx, kind, data)
            if stage == "committed" and terminal:
                await pause()

        Runner._emit_until_stopped = around_commit


def _listening_url(process):
    """让 Uvicorn 在子进程绑定随机端口，避免先抢占再释放端口的竞争。"""
    lines = []
    for line in process.stderr:
        lines.append(line)
        match = re.search(r"http://127\.0\.0\.1:[1-9]\d*", line)
        if match:
            return match.group()
    pytest.fail("Sample 启动失败\n" + "".join(lines))


@asynccontextmanager
async def sample(base, stage=None):
    """独立启动托管 CLI，模型与网关只允许走本机测试服务。"""
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               GAP_GATEWAY_URL=base + "/mcp/gateway", CHECKPOINT_URL=base + "/checkpoint")
    module = ["tests.test_gap_tool_process", stage] if stage else ["flowagent.cli"]
    process = subprocess.Popen(
        [sys.executable, "-m", *module, "serve", "--config", str(PROFILE), "--host", "127.0.0.1", "--port", "0"],
        cwd=ROOT, env=env, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
    )
    try:
        url = await asyncio.wait_for(asyncio.to_thread(_listening_url, process), 30)
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=15) as client:
            health = (await client.get("/health")).raise_for_status().json()
            assert health.get("tool_chat_versions") == ["gap-tool-chat-v1"], health
            assert health["tool_chat_protocols"] == ["openai_chat"]
            yield client
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
        with process.stderr:
            print(process.stderr.read(), file=sys.stderr)


@asynccontextmanager
async def upstream():
    """每例独享一组真实环回端点和请求计数，退出时解除所有等待。"""
    server = Probe()
    async with serve(server.app) as base:
        body = deepcopy(envelope(CASES[0], base, deadline=20_000)) | contracts()["required"]
        body["gateway"] = {"url": base + "/mcp/gateway", "token": "test-gateway", "tools": [TOOL]}
        body["model_connection"].update(auth_mode="api_key", api_key="test-model", input_token_limit=32768)
        try:
            yield server, base, body
        finally:
            server.resume_tail.set()
            server.release.set()


async def receipt(client, path=LOOKUP):
    """轮询到真正退出，再读同一个关联号，终态不能变化。"""
    async def wait_for_exit():
        """轮询只读取原执行，不提交第二次业务请求。"""
        while True:
            row = (await client.get(path)).raise_for_status().json()
            if row["exited"]:
                return row
            await asyncio.sleep(0.02)

    row = await asyncio.wait_for(wait_for_exit(), 5)
    assert (await client.get(path)).json() == row
    assert not (await client.post("/runs/cancel/" + row["native_id"])).json()["cancelled"]
    return row


def terminal(events):
    """核验唯一终态、正文拼接和所有进度事件的脱敏。"""
    result, = [event["data"]["result"] for event in events if event["kind"] == "run.finished"]
    assert events[-1]["kind"] == "run.finished"
    assert {event["run_id"] for event in events} == {result["run_id"]}
    assert "".join(event["data"]["text"] for event in events if event["kind"] == "text.delta") == result["reply"]
    public = json.dumps(events, ensure_ascii=False)
    for private in ("内部草稿", "_result", "test-model", "test-gateway", "secret-record", "arguments"):
        assert private not in public
    return result


async def test_stream_waits_for_done_then_publishes_one_recoverable_answer():
    """RN-02/07：暂停末帧时不派发，工具返回前可读进度，重启不恢复旧回执。"""
    async with upstream() as (server, base, body):
        server.tail_mode, server.pause = "pause", "tool"
        async with sample(base) as client:
            async with client.stream("POST", "/runs/stream", json=body) as response:
                response.raise_for_status()
                stream = sse(response)
                await asyncio.wait_for(server.at_tail.wait(), 8)
                events = [await anext(stream), await anext(stream)]
                assert [event["kind"] for event in events] == ["run.started", "step.started"]
                assert not server.calls
                server.resume_tail.set()
                await asyncio.wait_for(server.at_gate.wait(), 8)
                active = (await client.get(LOOKUP)).json()
                assert active == {"status": "running", "native_id": events[0]["run_id"], "exited": False}
                assert (await client.post("/runs", json=body)).status_code == 409
                server.release.set()
                events.extend([event async for event in stream])
            final = terminal(events)
            assert_one_read(final)
            assert [event["seq"] for event in events] == list(range(len(events)))
            kinds = [event["kind"] for event in events]
            assert kinds.index("tool.finished") < kinds.index("text.delta")
            assert server.values[0] not in str(server.models[0]) and server.values[0] + " kW" in final["reply"]
            assert final["tool_calls"][0]["call_ref"] == server.calls[0]["_meta"]["gap/toolCallId"]
            row = await receipt(client)
            assert row["native_id"] == final["run_id"] and row["text"] == final["reply"]
            for key in ("usage", "tool_chat", "tool_calls", "skill_receipts", "status"):
                assert row[key] == final[key]
        async with sample(base) as restarted:
            missing = await restarted.get(LOOKUP)
            assert missing.status_code == 404 and missing.json()["detail"] == "unknown correlation"
        assert len(server.lists) == len(server.calls) == 1 and len(server.models) == 2


async def test_eof_after_tool_usage_without_done_never_dispatches():
    """OA-04/05：有完整调用、结束原因与用量，但 SSE 缺少 [DONE]，禁止执行或重放。"""
    async with upstream() as (server, base, body), sample(base) as client:
        server.tail_mode = "missing"
        response = (await client.post("/runs/stream", json=body)).raise_for_status()
        failed = terminal([event async for event in sse(response)])
        assert failed["status"] == "failed" and not failed["reply"]
        assert failed["error"]["upstream_code"] == "invalid_tool_stream"
        assert not failed["recovery"]["fallback_attempted"] and not failed["tool_calls"]
        row = await receipt(client)
        assert row["status"] == "failed" and not row["text"]
        assert row["usage"]["model_requests"] == len(server.models) == len(server.lists) == 1
        assert row["usage"]["mcp_attempts"] == len(server.calls) == 0


async def test_disconnect_preserves_only_the_dispatched_call():
    """RN-07：网关收件后客户端关闭真实 TCP 流，退出回执保留唯一的未知尝试。"""
    async with upstream() as (server, base, body), sample(base) as client:
        server.pause = "tool"
        async with client.stream("POST", "/runs/stream", json=body) as response:
            response.raise_for_status()
            await asyncio.wait_for(server.at_gate.wait(), 8)
            stream = sse(response)
            first = await anext(stream)
            assert first["kind"] == "run.started"
            assert not (await client.get(LOOKUP)).json()["exited"]
        row = await receipt(client)
        assert row["native_id"] == first["run_id"] and row["status"] == "canceled"
        assert not row["text"] and row["usage"]["model_requests"] == row["usage"]["mcp_attempts"] == 1
        call, = row["tool_calls"]
        assert call["status"] == "unknown" and call.get("source_ref") is None
        assert call["call_ref"] == server.calls[0]["_meta"]["gap/toolCallId"]
        server.release.set()
        await asyncio.wait_for(server.tool_returned.wait(), 5)
        assert await receipt(client) == row
        assert len(server.lists) == len(server.calls) == len(server.models) == 1


async def test_previous_run_source_cannot_authorize_current_answer():
    """RN-01/05：两次独立查询，第二次引用历史里第一轮的真实来源也必须拒绝。"""
    async with upstream() as (server, base, body), sample(base) as client:
        server.actions *= 2
        first = (await client.post("/runs", json=body)).raise_for_status().json()
        assert_one_read(first)
        original = await receipt(client)
        server.previous_source = REF.search(first["reply"])[0]
        body["history"].append({"role": "assistant", "content": first["reply"]})
        body["correlation_id"] = "another-run"
        failed = (await client.post("/runs", json=body)).raise_for_status().json()
        assert failed["run_id"] != first["run_id"] and failed["status"] == "failed"
        assert failed["error"]["upstream_code"] == "tool_evidence_mismatch"
        assert not failed["reply"] and not failed["recovery"]["fallback_attempted"]
        current, = failed["tool_calls"]
        assert current["status"] == "success" and current["source_ref"] != first["tool_calls"][0]["source_ref"]
        assert current["source_ref"] in server.models[-1]["messages"][-1]["content"]
        assert server.previous_source in str(server.models[-1]["messages"])
        row = await receipt(client, "/runs/by-correlation/another-run")
        assert row["status"] == "failed" and not row["text"] and row["error"] == "tool_evidence_mismatch"
        assert await receipt(client) == original
        assert len(server.lists) == len(server.calls) == 2 and len(server.models) == 4


@pytest.mark.parametrize("stage", ["list", "model", "tail", "tool", "second", "publish", "commit", "committed"])
async def test_cancellation_boundaries(stage):
    """RN-06：在指定边界通过 HTTP 取消，已提交不可撤回，未提交不可继续执行。"""
    internal = stage in ("second", "publish", "commit", "committed")
    streaming = stage not in ("second", "commit", "committed")
    async with upstream() as (server, base, body), sample(base, stage if internal else None) as client:
        server.batch = stage == "second"
        server.pause = "checkpoint" if internal else stage
        task = asyncio.create_task(client.post("/runs/stream" if streaming else "/runs", json=body))
        try:
            await asyncio.wait_for(server.at_gate.wait(), 8)
            active = (await client.get(LOOKUP)).raise_for_status().json()
            assert active["status"] == "running" and not active["exited"]
            response = await client.post("/runs/cancel/" + active["native_id"])
            assert response.raise_for_status().json()["cancelled"] == (stage != "committed")
            if internal:
                assert (await client.get(LOOKUP)).json() == active
        finally:
            server.release.set()
            response = (await task).raise_for_status()
        final = terminal([item async for item in sse(response)]) if streaming else response.json()
        row = await receipt(client)
        assert row["native_id"] == active["native_id"] == final["run_id"]
        assert row["status"] == final["status"] and row["text"] == final["reply"]
        if stage == "committed":
            assert_one_read(final)
        else:
            assert final["status"] == "cancelled" and not final["reply"]
        models = int(stage != "list") + int(stage in ("publish", "commit", "committed"))
        calls = int(internal or stage == "tool")
        assert len(server.lists) == 1 and len(server.models) == final["usage"]["model_requests"] == models
        assert len(server.calls) == len(final["tool_calls"]) == final["usage"]["mcp_attempts"] == calls
        if calls:
            call, = final["tool_calls"]
            assert call["status"] == ("unknown" if stage == "tool" else "success")
            assert call["call_ref"] == server.calls[0]["_meta"]["gap/toolCallId"]
            assert server.calls[0]["arguments"] == {"snapshot_id": "S-42"}


if __name__ == "__main__":
    from flowagent.cli import main

    _install_checkpoint(sys.argv.pop(1))
    sys.exit(main())
