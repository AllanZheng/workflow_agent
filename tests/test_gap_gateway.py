"""WG-01～06：只读目录、无会话 RPC、请求隔离和结果不明。"""

import asyncio
import json
import uuid

import httpx
import pytest

from flowagent.core.contracts import FlowAgentCoreError

pytestmark = pytest.mark.anyio
ALIAS = "service__read_snapshot"
URL = "http://mcp:10621/mcp/gateway"


def spec(name=ALIAS, *, read=True, schema=None):
    """模拟 GAP 在网关出口提供的只读标记。"""
    return {"name": name, "description": "lookup", "inputSchema": schema or {"type": "object"},
            "annotations": {"readOnlyHint": read, "destructiveHint": not read}}


def rpc(request, result):
    """按每次请求的独立 ID 应答。"""
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": result})


def client(handler, *, token="only-test", tools=None, aliases=None):
    """每个实例独立配置令牌，注入 HTTP 传输层。"""
    from flowagent.clients.gap_gateway import GapGateway

    gateway = {"url": URL, "token": token, "tools": tools if tools is not None else [ALIAS]}
    return GapGateway(gateway, aliases if aliases is not None else [ALIAS], transport=httpx.MockTransport(handler))


async def test_only_exact_readonly_intersection_and_paired_meta():
    """原样保留别名，目录查询和调用使用不同请求号与调用关联号。"""
    captured = []

    def upstream(request):
        """核对令牌和真实请求体，绝不把关联号混入工具参数。"""
        assert request.url == URL and request.headers["authorization"] == "Bearer only-test"
        assert "x-api-key" not in request.headers
        body = json.loads(request.content)
        captured.append(body)
        if body["method"] == "tools/list":
            return rpc(request, {"tools": [spec(), spec("write", read=False), spec("other"), spec("extra")]})
        return rpc(request, {"isError": False, "structuredContent": {"value": 42}, "content": [{"text": "ignore"}]})

    gateway = client(upstream, tools=[ALIAS, "write", "other", "absent"], aliases=[ALIAS, "write", "extra", "absent"])
    try:
        item, = await gateway.list()
        assert (item.name, item.input_schema) == (ALIAS, {"type": "object"})
        for forbidden in ["other", "absent", "write", "extra"]:
            assert (await gateway.call_traced(forbidden, {}, "blocked")).status == "error"
        for key in ["x1", "x2"]:
            result = await gateway.call_traced(ALIAS, {"q": 1}, key)
            assert result.status == "success" and result.value == {"value": 42}
            assert captured[-1]["params"] == {"name": ALIAS, "arguments": {"q": 1}, "_meta": {"gap/toolCallId": key}}
        assert [row["method"] for row in captured] == ["tools/list", "tools/call", "tools/call"]
        assert len({row["id"] for row in captured} - {"x1", "x2"}) == 3
    finally:
        await gateway.aclose()


@pytest.mark.parametrize("tools", [
    [spec(), spec()], [spec(schema={"type": "bad"})],
    [spec(schema={"type": "object", "$ref": "https://invalid.example/private"})],
    [spec(schema={"$schema": "http://untrusted.invalid/other"})],
    [spec(schema={"properties": {"x": {"$dynamicRef": "file:///private"}}})],
    [spec(schema={"properties": {"x": {"$ref": "#/$defs/missing"}}})],
    [spec(schema={"properties": {"x": {"$schema": "http://unknown.invalid"}}})],
    [{"name": ALIAS, "annotations": {"readOnlyHint": True}}],
])
async def test_bad_directory_cannot_dispatch(tools):
    """目录歧义、非法 Schema 和外部引用均在提交前失败。"""
    calls = []

    def upstream(request):
        """只允许一次列举，拒绝失败后继续发起调用。"""
        calls.append(request.url)
        return rpc(request, {"tools": tools})

    gateway = client(upstream)
    try:
        with pytest.raises(FlowAgentCoreError):
            await gateway.list()
        assert (await gateway.call_traced(ALIAS, {}, "blocked")).status == "error"
        assert len(calls) == 1
    finally:
        await gateway.aclose()


@pytest.mark.parametrize(("fault", "status"), [
    ("forbidden", "error"), ("redirect", "error"), ("rpc", "error"), ("business", "error"),
    ("mismatch", "unknown"), ("missing", "unknown"), ("broken", "unknown"), ("timeout", "unknown"),
    ("disconnect", "unknown"), ("server", "unknown"),
    ("duplicate", "unknown"), ("nan", "unknown"),
])
async def test_failures_do_not_retry_or_reflect_data(fault, status, caplog):
    """区分明确拒绝与失联，不能泄露令牌、上游正文或参数。"""
    sent = []

    def upstream(request):
        """在已接收提交后分别模拟协议各层故障。"""
        sent.append(request)
        if len(sent) == 1:
            return rpc(request, {"tools": [spec()]})
        if fault == "timeout":
            raise httpx.ReadTimeout("private-raw")
        if fault == "disconnect":
            raise httpx.ReadError("private-raw")
        if fault in ("forbidden", "redirect", "server"):
            return httpx.Response({"forbidden": 403, "redirect": 307, "server": 502}[fault],
                                  text="private-raw", headers={"location": "http://elsewhere.invalid/"})
        if fault == "broken":
            return httpx.Response(200, content=b"{")
        if fault in ("duplicate", "nan"):
            data = '{"isError":true,"isError":false,"structuredContent":{}}' if fault == "duplicate" else (
                '{"structuredContent":{"x":NaN}}')
            return httpx.Response(200, text='{"jsonrpc":"2.0","id":"%s","result":%s}' % (
                json.loads(request.content)["id"], data))
        if fault == "mismatch":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": "other", "result": {}})
        if fault == "rpc":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"],
                                             "error": {"code": -32602, "message": "private-raw"}})
        if fault == "missing":
            return rpc(request, {"content": [{"type": "text", "text": "private-raw"}]})
        return rpc(request, {"isError": True, "structuredContent": {"message": "private-raw"}})

    gateway = client(upstream)
    try:
        await gateway.list()
        result = await gateway.call_traced(ALIAS, {"q": "private-raw"}, "r1")
        assert result.status == status and result.value is None
        assert len(sent) == 2 and "private-raw" not in str(result) + caplog.text
        assert "only-test" not in caplog.text
    finally:
        await gateway.aclose()


async def test_concurrent_runs_and_cancellation_are_isolated():
    """同名工具并发使用不同令牌，取消后不能重发。"""
    pending = asyncio.Event()
    sent = []

    async def upstream(request):
        """仅挂起一个 Run，其他 Run 正常退出。"""
        token = request.headers["authorization"]
        if json.loads(request.content)["method"] == "tools/list":
            return rpc(request, {"tools": [spec()]})
        sent.append(token)
        if token == "Bearer a":
            pending.set()
            await asyncio.Event().wait()
        return rpc(request, {"structuredContent": {"run": token[-1]}, "isError": False})

    async def execute(token):
        """建立和释放本次调用的 HTTP 资源。"""
        gateway = client(upstream, token=token)
        try:
            await gateway.list()
            return await gateway.call_traced(ALIAS, {}, uuid.uuid4().hex)
        finally:
            await gateway.aclose()
            assert gateway.closed

    first = asyncio.create_task(execute("a"))
    try:
        second = await execute("b")
        assert second.value == {"run": "b"}
        await asyncio.wait_for(pending.wait(), 1)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    assert first.cancelled() and sorted(sent) == ["Bearer a", "Bearer b"]


def test_trusted_gateway_is_selected_by_server_only():
    """客户端不能把当前令牌转发给另一个本地服务。"""
    from flowagent.clients.gap_gateway import validate_gateway

    gateway = {"url": "http://127.0.0.1:19456/mcp/gateway", "token": "only-test", "tools": [ALIAS]}
    with pytest.raises(ValueError):
        validate_gateway(gateway)
    validate_gateway(gateway, trusted_url=gateway["url"])
    with pytest.raises(ValueError):
        validate_gateway(gateway, trusted_url=URL)


def test_local_reference_is_validated_without_network():
    """合法文档内引用可继续约束原始参数类型。"""
    from flowagent.core.tool_schema import compile_schema

    schema = {"$defs": {"count": {"type": "integer"}}, "properties": {"n": {"$ref": "#/$defs/count"}}}
    validator = compile_schema(schema)
    assert validator.is_valid({"n": 1}) and not validator.is_valid({"n": "1"})


@pytest.mark.parametrize("stage", ["list", "call"])
async def test_gateway_cannot_reflect_its_credential_into_model_input(stage, caplog):
    """网关误回显 Authorization 时拒绝目录或结果，禁止交给模型。"""
    def reflected(request):
        """模拟受信服务错误地回显本次凭据。"""
        token = request.headers["authorization"]
        if json.loads(request.content)["method"] == "tools/list":
            return rpc(request, {"tools": [{**spec(), "description": token if stage == "list" else "normal"}]})
        return rpc(request, {"isError": False, "structuredContent": {"value": token}})

    gateway = client(reflected)
    try:
        if stage == "list":
            with pytest.raises(FlowAgentCoreError):
                await gateway.list()
        else:
            await gateway.list()
            result = await gateway.call_traced(ALIAS, {}, "t1")
            assert result.status != "success" and result.value is None
        assert "only-test" not in caplog.text
    finally:
        await gateway.aclose()
