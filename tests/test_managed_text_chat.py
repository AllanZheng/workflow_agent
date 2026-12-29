"""用真实环回连接验证托管入口、首段时序及失败契约。"""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from flowagent.adapters.http import build_http_app
from tests.test_text_protocols import CASES, CONTRACT

CONFIG = Path(__file__).resolve().parents[1] / "configs/managed-text.example.json"


@asynccontextmanager
async def serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(0.01)
            assert server.started, "环回测试服务启动失败"
            yield url
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)


def managed():
    assert CONFIG.is_file(), "缺少请求级模型配置"
    return build_http_app({"config_path": CONFIG})


def envelope(case, base, *, key=None, correlation_id="test-run", deadline=5000):
    connection = {
        "id": case["protocol"], "protocol": case["protocol"], "endpoint": base + "/team/v1",
        "model": case["model"], "auth_mode": case["auth_mode"], "input_token_limit": 1000,
        "output_token_limit": CONTRACT["output_token_limit"], "protocol_options": case["protocol_options"],
    }
    if case["auth_mode"] == "api_key":
        connection["api_key"] = key or CONTRACT["api_key"]
    return {
        "workflow": "chat", "inputs": {"message": CONTRACT["message"]}, "history": CONTRACT["history"],
        "system": CONTRACT["system"], "remaining_ms": deadline, "model_connection": connection,
        "correlation_id": correlation_id,
    }


def frame(payload):
    return "data: " + (payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)) + "\n\n"


@pytest.mark.parametrize("case", CASES, ids=["openai", "claude", "gemini"])
def test_printable_internal_spaces_in_credentials_remain_supported(case):
    """平台允许的内部空格保留，空白和换行必须在请求前拒绝。"""
    async def scenario():
        """真实环回服务确认独立模型凭据未被截断。"""
        calls = []
        upstream = FastAPI()

        @upstream.post(case["path"])
        async def respond(request: Request):
            """只记录是否收到预期凭据。"""
            calls.append(any("example key" in value for value in request.headers.values()))
            return case["response"]

        async with serve(upstream) as base, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=managed()), base_url="http://local"
        ) as client:
            data = envelope(case, base)
            for key in ("  ", "trailing ", " leading", "header\nline", "example key"):
                data["model_connection"].update(auth_mode="api_key", api_key=key)
                response = await client.post("/runs", json=data)
                assert response.status_code == (200 if key == "example key" else 422)
                if key == "example key":
                    assert response.json()["status"] == "completed"
                    assert key not in response.text
            assert calls == [True]

    asyncio.run(scenario())


async def sse(response):
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            yield json.loads(line[6:])


@pytest.mark.parametrize(("case", "prefix"), list(zip(CASES, (2, 3, 1))), ids=["openai", "claude", "gemini"])
def test_first_delta_arrives_while_upstream_is_paused(case, prefix):
    async def scenario():
        release_tail = asyncio.Event()
        calls = []

        async def respond(request: Request):
            body = await request.json()
            stream = body.get("stream", request.query_params.get("alt") == "sse")
            calls.append(stream)
            assert body == {**case["body"], **({"stream": stream} if case["protocol"] != "gemini" else {})}
            if not stream:
                return case["response"]

            async def frames():
                for item in case["frames"][:prefix]:
                    yield frame(item)
                await release_tail.wait()
                for item in case["frames"][prefix:]:
                    yield frame(item)

            return StreamingResponse(frames(), media_type="text/event-stream")

        upstream = FastAPI()
        for path in {case["path"], case.get("stream_path", case["path"]).split("?")[0]}:
            upstream.add_api_route(path, respond, methods=["POST"])
        app = managed()
        async with serve(upstream) as base, serve(app) as flow, httpx.AsyncClient(timeout=3) as client:
            payload = envelope(case, base)
            plain = (await client.post(flow + "/runs", json=payload)).json()
            assert plain["status"] == "completed" and plain["reply"] == "甲乙"
            async with client.stream("POST", flow + "/runs/stream", json=payload) as response:
                response.raise_for_status()
                chunks, finished = [], []
                try:
                    async for item in sse(response):
                        if item["kind"] == "text.delta":
                            chunks.append(item["data"]["text"])
                            if len(chunks) == 1:
                                assert chunks == ["甲"] and not release_tail.is_set()
                                release_tail.set()
                        if item["kind"] == "run.finished":
                            finished.append(item["data"]["result"])
                finally:
                    release_tail.set()
            final, = finished
            assert "".join(chunks) == final["reply"] == "甲乙"
            assert final["actual_model"] == plain["actual_model"] == case["actual_model"]
            assert final["usage"]["model_requests"] == 1
            assert final["usage"]["tokens_in"] == 8
            assert calls == [False, True]

    asyncio.run(scenario())


def test_managed_profile_can_start_without_env_and_isolates_connections(monkeypatch):
    for key in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"):
        monkeypatch.delenv(key, raising=False)

    async def scenario():
        app = managed()
        upstream = FastAPI()
        arrived = asyncio.Event()
        seen = set()

        async def respond(request: Request):
            key = request.headers.get("x-api-key") or request.headers.get("x-goog-api-key")
            seen.add((request.url.path, key))
            if len(seen) == 2:
                arrived.set()
            await asyncio.wait_for(arrived.wait(), 2)
            return CASES[1 if request.url.path.endswith("/messages") else 2]["response"]

        upstream.add_api_route(CASES[1]["path"], respond, methods=["POST"])
        upstream.add_api_route(CASES[2]["path"], respond, methods=["POST"])
        async with serve(upstream) as base, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://flow"
        ) as client:
            assert (await client.get("/health")).json()["workflows"] == ["chat"]
            for path in ("/runs", "/runs/stream"):
                response = await client.post(path, json={"workflow": "chat", "inputs": {"message": "test"}})
                assert response.status_code == 422
            requests = [envelope(case, base, key=f"only-{i}", correlation_id=f"call-{i}")
                        for i, case in enumerate(CASES[1:])]
            responses = await asyncio.gather(*(client.post("/runs", json=payload) for payload in requests))
            assert {tuple(sorted((r.json()["correlation_id"], r.json()["actual_model"]))) for r in responses} == {
                ("call-0", "claude-reported"), ("call-1", "gemini-reported")}
            assert seen == {(CASES[1]["path"], "only-0"), (CASES[2]["path"], "only-1")}
            assert not any("only-" in response.text for response in responses)

    asyncio.run(scenario())


@pytest.mark.parametrize(("failure", "expected"), [
    ("context", "context_limit_exceeded"), ("auth", "authentication_error"),
    ("empty", "empty_output"), ("broken", "stream_interrupted"), ("timeout", "deadline_exceeded"),
])
def test_managed_failure_has_no_hidden_retry(failure, expected):
    async def scenario():
        case = CASES[1]
        app, upstream = managed(), FastAPI()
        calls = 0

        @upstream.post(case["path"])
        async def respond():
            nonlocal calls
            calls += 1
            if failure == "context":
                return JSONResponse(case["context_error"], 400)
            if failure == "auth":
                return JSONResponse({"error": {"type": "authentication_error", "message": CONTRACT["api_key"]}}, 401)
            if failure == "broken":
                return StreamingResponse(iter([frame(item) for item in case["frames"][:3]]), media_type="text/event-stream")
            if failure == "timeout":
                await asyncio.sleep(2)
            return {"content": [], "stop_reason": "max_tokens"}

        async with serve(upstream) as base, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://flow"
        ) as client:
            stream = failure == "broken"
            response = await client.post("/runs/stream" if stream else "/runs",
                                         json=envelope(case, base, deadline=1200 if failure == "timeout" else 5000))
            assert response.status_code == 200
            if stream:
                result, = [item["data"]["result"] async for item in sse(response) if item["kind"] == "run.finished"]
            else:
                result = response.json()
            assert result["status"] == "failed"
            assert result["error"]["upstream_code"] in ({expected, "upstream_timeout"} if failure == "timeout" else {expected})
            assert result["usage"]["model_requests"] == calls == 1
            assert result["usage"]["model_retries"] == 0 and not result["recovery"]["fallback_attempted"]
            assert CONTRACT["api_key"] not in response.text

    asyncio.run(scenario())


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["protocol"])
def test_truncated_managed_response_keeps_visible_text_and_raw_reason(case):
    async def scenario():
        app, upstream = managed(), FastAPI()

        @upstream.post(case["path"])
        async def respond():
            raw = json.dumps(case["response"], ensure_ascii=False).replace(f'"{case["finish"]}"', f'"{case["limit"]}"')
            return json.loads(raw)

        async with serve(upstream) as base, httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://flow"
        ) as client:
            result = (await client.post("/runs", json=envelope(case, base))).json()
            assert (result["reply"], result["status"], result["finish_reason"]) == ("甲乙", "completed", "output_limit")
            assert result["raw_finish_reason"] == case["limit"] and result["truncated"]

    asyncio.run(scenario())
