"""托管聊天专用的无会话 GAP 网关。目录和令牌的生命周期为一次 Run。"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from urllib.parse import urlsplit

import httpx

from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, ToolCallSpec, ToolResultData
from flowagent.core.diagnostics import safe_stack
from flowagent.core.tool_schema import compile_schema, strict_object

LOG = logging.getLogger(__name__)
DEFAULT_GATEWAY = "http://mcp:10621/mcp/gateway"
ALIAS = re.compile(r"[A-Za-z0-9_-]{1,64}")


def validate_aliases(items) -> list[str]:
    """按网关实际别名校验，不拼接本地 MCP 服务器前缀。"""
    if (not isinstance(items, list) or any(not isinstance(x, str) or not ALIAS.fullmatch(x) for x in items)
            or len(set(items)) != len(items)):
        raise ValueError("invalid_tool_aliases")
    return items


def validate_gateway(gateway: dict, trusted_url: str | None = None) -> None:
    """服务端固定唯一聊天入口，缺省使用标准 GAP 容器地址。"""
    if not isinstance(gateway, dict) or set(gateway) != {"url", "token", "tools"}:
        raise ValueError("invalid_gateway")
    url, token = gateway["url"], gateway["token"]
    if not isinstance(url, str) or not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError("invalid_gateway")
    target = urlsplit(url)
    if (target.scheme not in ("http", "https") or not target.hostname or target.port == 0
            or target.username is not None or target.query or target.fragment or any(c.isspace() for c in url)):
        raise ValueError("invalid_gateway")
    if url != (trusted_url if trusted_url is not None else DEFAULT_GATEWAY):
        raise ValueError("untrusted_gateway")
    validate_aliases(gateway["tools"])


class _Failure(Exception):
    """仅传递稳定错误码与派发结果，不携带网关报文。"""

    def __init__(self, code: str, *, unknown: bool = False):
        """无法确认已发送请求的结果时禁止重试。"""
        super().__init__(code)
        self.code, self.unknown = code, unknown


class GapGateway:
    """凭据仅随本 Run 的两个 JSON-RPC 方法发送，不使用代理和跳转。"""

    def __init__(self, gateway: dict, aliases: list[str], *, run_id="", trusted_url=None, transport=None):
        """冻结授权和声明交集，实际只读目录在 list 时再核对。"""
        validate_gateway(gateway, trusted_url)
        self._allowed = frozenset(validate_aliases(aliases)).intersection(gateway["tools"])
        self._catalog: dict[str, ToolCallSpec] = {}
        self._url, self._run_id = gateway["url"], run_id
        self._client = httpx.AsyncClient(
            headers={"Authorization": "Bearer " + gateway["token"]},
            transport=transport, trust_env=False, follow_redirects=False, timeout=None,
        )

    @property
    def closed(self) -> bool:
        """供资源回收和窗口检查使用。"""
        return self._client.is_closed

    async def aclose(self):
        """释放本轮连接池及授权。"""
        self._catalog.clear()
        self._client.headers.pop("Authorization", None)
        await self._client.aclose()

    async def _request(self, method: str, params: dict, ref: str = "") -> dict:
        """分层判定 HTTP、RPC、业务错误，调用上限由执行上下文统一控制。"""
        rpc_id = uuid.uuid4().hex
        start = time.monotonic()
        try:
            response = await self._client.post(self._url, json={
                "jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params,
            })
            if not response.is_success:
                if response.status_code in (401, 403):
                    raise _Failure("tool_not_allowed")
                raise _Failure("gateway_http_error", unknown=response.status_code >= 500 or response.status_code == 408)
            data = strict_object(response.content)
            if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or data.get("id") != rpc_id:
                raise _Failure("gateway_mismatched_response", unknown=True)
            if "error" in data:
                raise _Failure("gateway_rpc_error", unknown="result" in data or not isinstance(data["error"], dict))
            result = data.get("result")
            if not isinstance(result, dict):
                raise _Failure("gateway_invalid_response", unknown=True)
            token = self._client.headers["Authorization"].removeprefix("Bearer ")
            if len(token) >= 4 and token in json.dumps(result, ensure_ascii=False):
                raise _Failure("gateway_invalid_response", unknown=True)
            if result.get("isError") is True:
                details = result.get("structuredContent")
                code = details.get("code") if isinstance(details, dict) else None
                if code in ("tool_not_allowed", "grant_expired", "grant_invalid", "snapshot_request_mismatch"):
                    raise _Failure("tool_not_allowed")
                raise _Failure("gateway_tool_error", unknown=code in ("tool_timeout", "unknown"))
            if result.get("isError", False) is not False:
                raise _Failure("gateway_invalid_response", unknown=True)
            if method == "tools/call" and not isinstance(result.get("structuredContent"), dict):
                raise _Failure("gateway_invalid_response", unknown=True)
            return result
        except (httpx.HTTPError, ValueError, RecursionError, _Failure) as exc:
            failure = exc if isinstance(exc, _Failure) else _Failure(
                "gateway_transport_error" if isinstance(exc, httpx.HTTPError) else "gateway_invalid_response",
                unknown=not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
            )
            LOG.warning("GAP failure stage=%s run=%s ref=%s code=%s elapsed_ms=%.1f\n%s",
                        method, self._run_id, ref, failure.code, (time.monotonic() - start) * 1000, safe_stack(exc))
            raise failure from None

    async def list(self) -> list[ToolCallSpec]:
        """先构造完整目录，再一次性替换，出错时不能沿用旧授权。"""
        self._catalog.clear()
        if not self._allowed:
            return []
        try:
            result = await self._request("tools/list", {})
            tools = result.get("tools")
            if not isinstance(tools, list) or result.get("nextCursor"):
                raise ValueError("incomplete_catalog")
            selected, seen = {}, set()
            for tool in tools:
                name = tool.get("name") if isinstance(tool, dict) else None
                if not isinstance(name, str) or name in seen:
                    raise ValueError("ambiguous_alias")
                seen.add(name)
                annotations = tool.get("annotations")
                if (name not in self._allowed or not isinstance(annotations, dict)
                        or annotations.get("readOnlyHint") is not True
                        or annotations.get("destructiveHint", False) is not False):
                    continue
                schema = tool.get("inputSchema")
                compile_schema(schema)
                description = tool.get("description", "")
                if not isinstance(description, str):
                    raise ValueError("invalid_tool_description")
                selected[name] = ToolCallSpec(name, description, schema)
            self._catalog = selected
            return list(selected.values())
        except (_Failure, ValueError) as exc:
            code = exc.code if isinstance(exc, _Failure) else "invalid_tool_catalog"
            if isinstance(exc, ValueError):
                LOG.warning("GAP catalog run=%s code=%s\n%s", self._run_id, code, safe_stack(exc))
            error = ErrorCode.AUTHORIZATION_DENIED if code == "tool_not_allowed" else ErrorCode.CAPABILITY_UNAVAILABLE
            raise FlowAgentCoreError(error, code, upstream_code=code) from None

    def allows(self, name: str) -> bool:
        """本地复核冻结交集，网关在真实派发时另外复核当前授权和租约。"""
        return not self.closed and name in self._catalog

    async def call_traced(self, name: str, arguments: dict, call_ref: str) -> ToolResultData:
        """模型 ID 不出模型协议。调用关联号只能通过 GAP 元数据提交。"""
        if not self.allows(name) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", call_ref):
            return ToolResultData.error("tool_not_allowed", "tool_not_allowed")
        try:
            result = await self._request("tools/call", {
                "name": name, "arguments": arguments, "_meta": {"gap/toolCallId": call_ref},
            }, call_ref)
        except _Failure as exc:
            if exc.unknown:
                return ToolResultData.unknown("unknown")
            return ToolResultData.error(exc.code, exc.code)
        return ToolResultData.success(result["structuredContent"])
