"""GAP 在托管模式按关联号读取同一任务，取消回执不能代替退出。"""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from tests.test_managed_text_chat import CASES, envelope, frame, managed, serve


@pytest.mark.parametrize("stream", [False, True])
def test_receipt_tracks_one_execution(stream):
    """暂停模型，查运行态和终态，验证查询不会导致重发。"""
    async def scenario():
        """在环回服务核实协议入参、正文、原生 ID 及退出状态。"""
        model = FastAPI()
        started, resume = asyncio.Event(), asyncio.Event()
        bodies = []
        case = CASES[0]

        @model.post(case["path"])
        async def respond(request: Request):
            """模拟可控的上游等待，分别返回 SSE 和普通响应。"""
            bodies.append(await request.json())
            started.set()
            await resume.wait()
            if stream:
                return StreamingResponse(iter(map(frame, case["frames"])), media_type="text/event-stream")
            return case["response"]

        async with serve(model) as base, serve(managed()) as url, httpx.AsyncClient(base_url=url) as client:
            payload = envelope(case, base)
            payload["model_connection"]["protocol_options"] = {"reasoning_effort": "none"}
            path = "/runs/by-correlation/test-run"
            assert (await client.get(path)).status_code == 404
            submit = "/runs/stream" if stream else "/runs"
            task = asyncio.create_task(client.post(submit, json=payload))
            try:
                await asyncio.wait_for(started.wait(), 4)
                current = await client.get(path)
                assert current.status_code == 200
                row = current.json()
                assert row["status"] == "running" and not row["exited"]
                assert (await client.post(submit, json=payload)).status_code == 409
            finally:
                resume.set()
                response = await task
            assert response.status_code == 200
            assert len(bodies) == 1 and bodies[0]["reasoning_effort"] == "none"
            result = (await client.get(path)).json()
            assert result["status"] == "completed" and result["text"] == "甲乙"
            assert result["native_id"] == row["native_id"] and result["exited"]
            assert row["native_id"] in response.text
            assert "api_key" not in result

    asyncio.run(scenario())


def test_disconnect_releases_after_runner_cleanup():
    """客户端中断 SSE 后，仍能确认执行退出而不伪造成功正文。"""
    async def scenario():
        """从真实 TCP 流读到启动事件后断开，再从另一连接查询。"""
        model = FastAPI()
        case = CASES[0]
        resume = asyncio.Event()

        @model.post(case["path"])
        async def respond():
            """让上游保持等待，保证断连发生在终态之前。"""
            await resume.wait()
            return StreamingResponse(iter(map(frame, case["frames"])), media_type="text/event-stream")

        app = managed()
        async with serve(model) as base, serve(app) as url, httpx.AsyncClient(base_url=url) as client:
            try:
                # 明确关闭 TCP，不让连接池在后台继续消费流。
                reader, writer = await asyncio.open_connection("127.0.0.1", httpx.URL(url).port)
                body = json.dumps(envelope(case, base)).encode()
                writer.write(b"POST /runs/stream HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                             + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
                await asyncio.wait_for(reader.readuntil(b"run.started"), 4)
                writer.close()
                await writer.wait_closed()
                for _ in range(60):
                    row = (await client.get("/runs/by-correlation/test-run")).json()
                    if row["exited"]:
                        break
                    await asyncio.sleep(0.025)
                assert row["exited"] and row["status"] != "completed"
                assert not row["text"] and not app.state.runner._active
            finally:
                resume.set()

    asyncio.run(scenario())
