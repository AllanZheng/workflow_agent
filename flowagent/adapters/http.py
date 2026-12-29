"""原生 HTTP 适配：/runs、/runs/stream、/health（技术方案 §6.1）。

契约：
- POST /runs 等待 RunResult；已接受业务失败仍 200，保留 usage 与错误链。
- POST /runs/stream 相同输入 → SSE RunEvent（data: json），唯一 run.finished；
  SSE 建立后不改变 HTTP 状态。
- GET /health 进程/配置健康；不触发付费模型请求。
- 信封非法 422；未知 profile 404；并发准入过载 429。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import aclosing, contextmanager
import os
import re
import uuid
from urllib.parse import urlsplit
from typing import Any

from flowagent.app import build_managed_context, build_runner
from flowagent.clients.text_protocols import TEXT_PROTOCOLS, TextConnection
from flowagent.config import load_profile_config, request_model_source, select_profile
from flowagent.core.context import RunContext
from flowagent.core.contracts import RunInput, RunResult, Status


TOOL_VERSION = "gap-tool-chat-v1"
EVENT_FIELDS = {
    "run.started": ("workflow",),
    "step.started": ("round", "terminal_tool"),
    "step.finished": ("round", "published", "terminal_tool", "status"),
    "tool.finished": ("name", "status"),
    "text.delta": ("text",),
    "run.finished": ("result",),
}


def _tool_settings(payload: dict, trusted_url: str | None):
    """校验显式协议，业务文本、历史及工具参数都不能覆盖运行上限和网关。"""
    from flowagent.clients.gap_gateway import validate_aliases, validate_gateway

    policy = payload["tool_chat"]
    if not isinstance(policy, dict) or policy.get("version") != TOOL_VERSION:
        raise ValueError("unsupported_tool_chat_version")
    required = {"version", "policy", "aliases", "max_rounds", "model_total", "tool_total"}
    if set(policy) - {"skill"} != required or policy["policy"] not in ("auto", "required"):
        raise ValueError("invalid_skill_policy")
    limits = (("max_rounds", 1, 24), ("model_total", 0, 24), ("tool_total", 0, 32))
    if any(type(policy[k]) is not int or not low <= policy[k] <= high for k, low, high in limits):
        raise ValueError("invalid_tool_budget")
    key = payload.get("correlation_id")
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", key):
        raise ValueError("invalid_correlation_id")
    if "skill" in policy:
        skill = policy["skill"]
        if (not isinstance(skill, dict) or set(skill) != {"version_id", "digest"}
                or not isinstance(skill["version_id"], str) or not isinstance(skill["digest"], str)
                or not re.fullmatch("[a-f0-9]{64}", skill["digest"])
                or not isinstance(payload.get("system"), str) or not payload["system"].strip()):
            raise ValueError("invalid_skill_policy")
        if str(uuid.UUID(skill["version_id"])) != skill["version_id"]:
            raise ValueError("invalid_skill_policy")
    aliases = validate_aliases(policy["aliases"])
    if aliases or "gateway" in payload:
        validate_gateway(payload.get("gateway"), trusted_url)
    return policy


def build_http_app(settings: dict[str, Any]) -> Any:
    """settings: {config_path, profile_name?, fallback_owner?}；返回 FastAPI 实例。"""
    try:
        from fastapi import FastAPI, HTTPException
        from fastapi.exceptions import RequestValidationError
        from fastapi.responses import JSONResponse, StreamingResponse
    except ImportError as exc:  # pragma: no cover - api extra 未安装
        raise RuntimeError("fastapi not installed; install flowagent[api]") from exc

    config = load_profile_config(settings["config_path"])
    profile_name = settings.get("profile_name")
    try:
        profile = select_profile(config, profile_name)
    except Exception:  # noqa: BLE001 - 未知 profile：启动即报错（404 语义）
        raise
    managed = request_model_source(profile)
    gateway_url = settings.get("gateway_url", os.environ.get("GAP_GATEWAY_URL"))
    runner = build_runner(profile, fallback_owner=settings.get("fallback_owner", "local"))
    max_active = int(profile.get("max_active_runs", config.get("max_active_runs", 8)))
    admission = asyncio.Semaphore(max_active)
    app = FastAPI(title="flowagent native", version="3")
    active = {}
    receipts = OrderedDict()

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        """结构错误只回传稳定原因，防止框架将包含连接凭据的请求原样回显。"""
        return JSONResponse({"detail": "invalid_envelope"}, status_code=422)

    def check_available(request):
        """同一关联号运行期间拒绝并发提交，保留旧客户端顺序复用的语义。"""
        if managed and request.correlation_id and request.correlation_id in active:
            raise HTTPException(409, "correlation already running")

    @contextmanager
    def observe(request, context):
        """仅追踪托管聊天。结束执行和流清理后再发布退出凭据。"""
        key = request.correlation_id
        result = {}
        if context is None or not key:
            yield result
            return
        check_available(request)
        active[key] = context.run_id
        receipts.pop(key, None)
        try:
            yield result
        finally:
            active.pop(key)
            error = result.get("error") or {}
            # 传输层可能先断开，独立核验执行清理，不能把断连本身当作退出证明。
            exited = context.diagnostics.get("managed_cleanup_complete") is True
            if not result and context.managed_chat.tool_chat is not None:
                # 断流没有转交 run.finished，仍可从已清理的上下文核对真正派发的尝试。
                interrupted = RunResult(context.run_id, Status.CANCELLED, usage=context.usage,
                                        managed_text={"correlation_id": key})
                runner.attach_tool_receipts(context, interrupted)
                result = interrupted.to_public_dict()
                result["status"] = "canceled" if exited else "unknown"
            receipts[key] = {
                "native_id": context.run_id, "exited": exited,
                "status": result.get("status", "canceled" if exited else "unknown"),
                "text": result.get("reply", "") if result.get("status") == "completed" else "",
                "error": error.get("upstream_code"), "model": result.get("actual_model"),
                "finish_reason": result.get("finish_reason"), "usage": result.get("usage"),
                **{field: result[field] for field in ("tool_chat", "tool_calls", "skill_receipts",
                                                       "raw_finish_reason", "execution_path", "correlation_id")
                   if field in result and "tool_chat" in result},
            }
            if len(receipts) > 256:
                receipts.popitem(last=False)

    @app.get("/runs/by-correlation/{correlation_id}")
    async def inspect_run(correlation_id: str):
        """仅供可信内部平台查询托管任务，服务不得直接暴露在公网。"""
        if correlation_id in active:
            return {"native_id": active[correlation_id], "status": "running", "exited": False}
        if correlation_id not in receipts:
            raise HTTPException(404, "unknown correlation")
        return receipts[correlation_id]

    def _parse_run_input(payload: dict[str, Any]) -> RunInput:
        workflow = payload.get("workflow") if isinstance(payload, dict) else None
        if not isinstance(workflow, str) or not workflow.strip():
            raise HTTPException(status_code=422, detail="invalid envelope: workflow required")
        inputs = payload.get("inputs")
        if inputs is not None and not isinstance(inputs, dict):
            raise HTTPException(status_code=422, detail="invalid envelope: inputs must be object")
        history = payload.get("history", [])
        if not isinstance(history, list):
            raise HTTPException(status_code=422, detail="invalid envelope: history must be list")
        continuation = payload.get("continuation")
        if continuation is not None and not isinstance(continuation, dict):
            raise HTTPException(status_code=422, detail="invalid envelope: continuation must be object")
        if managed:
            message = (inputs or {}).get("message")
            if (workflow != "chat" or not isinstance(message, str) or not message.strip()
                    or any(not isinstance(item, dict) or item.get("role") not in ("user", "assistant")
                           or not isinstance(item.get("content"), str) for item in history)
                    or (payload.get("correlation_id") is not None and not isinstance(payload["correlation_id"], str))):
                raise HTTPException(422, "invalid managed chat message or history")
            # 业务输入只提取文本，不继承信封中的连接配置或其他字段。
            return RunInput("chat", {"message": message},
                            history=[{"role": item["role"], "content": item["content"]} for item in history],
                            correlation_id=payload.get("correlation_id"))
        optional = {}
        if "history" in payload:
            optional["history"] = [dict(item) for item in history if isinstance(item, dict)]
        if "continuation" in payload:
            optional["continuation"] = continuation
        return RunInput(
            workflow=payload["workflow"],
            inputs=dict(inputs or {}),
            correlation_id=payload.get("correlation_id"),
            **optional,
        )

    def _managed_context(payload: dict[str, Any], *, streaming: bool) -> RunContext | None:
        """先完成全部信封检查，再创建运行级连接，未协商旧请求保持原状。"""
        if not managed:
            if "tool_chat" in payload:
                raise HTTPException(422, "tool_model_unsupported")
            return None
        tool_chat = None
        if "tool_chat" in payload:
            try:
                tool_chat = _tool_settings(payload, gateway_url)
            except ValueError as exc:
                reason = str(exc)
                allowed = {"invalid_gateway", "untrusted_gateway", "invalid_skill_policy", "invalid_tool_budget",
                           "unsupported_tool_chat_version", "invalid_correlation_id", "invalid_tool_aliases"}
                raise HTTPException(422, reason if reason in allowed else "invalid_tool_chat") from None
        connection = payload.get("model_connection")
        if not isinstance(connection, dict):
            raise HTTPException(422, "invalid_model_connection" if tool_chat else "managed chat requires model_connection")
        protocol, auth_mode = connection.get("protocol"), connection.get("auth_mode")
        if tool_chat and protocol != "openai_chat":
            raise HTTPException(422, "tool_model_unsupported")
        if not isinstance(protocol, str) or protocol not in TEXT_PROTOCOLS or auth_mode not in ("api_key", "none"):
            raise HTTPException(422, "invalid text protocol or auth_mode")
        endpoint = connection.get("endpoint")
        model = connection.get("model")
        key = connection.get("api_key")
        identifier = connection.get("id")
        if any(not isinstance(value, str) or not value.strip() for value in (endpoint, model, identifier)):
            raise HTTPException(422, "model_connection requires id, endpoint and model")
        try:
            url = urlsplit(endpoint)
            if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
                    or url.fragment or url.query or any(char.isspace() for char in endpoint)):
                raise ValueError
            _ = url.port
        except ValueError:
            raise HTTPException(422, "invalid model endpoint") from None
        # 保留平台允许的可打印内部空格，拒绝空值、首尾空白与控制字符。
        if auth_mode == "api_key" and (not isinstance(key, str) or not key or key != key.strip()
                                       or not key.isascii() or not key.isprintable()):
            raise HTTPException(422, "invalid API Key for managed connection")
        limit_in, limit_out = connection.get("input_token_limit"), connection.get("output_token_limit")
        if any(type(value) is not int or value <= 0 for value in (limit_in, limit_out)):
            raise HTTPException(422, "managed chat requires positive token limits")
        options = connection.get("protocol_options", {})
        if not isinstance(options, dict):
            raise HTTPException(422, "protocol_options must be an object")
        if protocol == "openai_chat" and (
            options.get("output_token_field", "max_tokens") not in ("max_tokens", "max_completion_tokens")
            or options.get("system_role", "system") not in ("system", "developer")
        ):
            raise HTTPException(422, "invalid OpenAI text protocol options")
        system, remaining_ms = payload.get("system", ""), payload.get("remaining_ms")
        if (not isinstance(system, str) or type(remaining_ms) not in (int, float)
                or not 0 < remaining_ms <= 2_147_483_647):
            raise HTTPException(422, "invalid system or remaining_ms")
        model_connection = TextConnection(
            id=identifier, protocol=protocol, endpoint=endpoint, model=model, auth_mode=auth_mode,
            api_key=key if auth_mode == "api_key" else None, input_token_limit=limit_in,
            output_token_limit=limit_out, protocol_options=options,
        )
        return build_managed_context(model_connection, system=system, streaming=streaming, remaining_ms=remaining_ms,
                                     tool_chat=tool_chat, gateway=payload.get("gateway"), gateway_url=gateway_url)


    @app.post("/runs")
    async def runs(payload: dict[str, Any]) -> Any:
        request = _parse_run_input(payload)
        check_available(request)
        if admission.locked():
            raise HTTPException(status_code=429, detail="max active runs reached")
        async with admission:
            context = _managed_context(payload, streaming=False)
            with observe(request, context) as receipt:
                result = await runner.run(request, context=context)
                receipt.update(result.to_public_dict())
        return receipt

    @app.post("/runs/stream")
    async def runs_stream(payload: dict[str, Any]) -> Any:
        request = _parse_run_input(payload)
        check_available(request)
        if admission.locked():
            raise HTTPException(status_code=429, detail="max active runs reached")

        context = _managed_context(payload, streaming=True)
        receipt = {}

        async def event_source() -> Any:
            """Record the public terminal event without retaining the connection."""
            async with admission, aclosing(runner.stream(request, context=context)) as events:
                import json as _json

                async for event in events:
                    if event.kind.value == "run.finished":
                        receipt.update(event.data["result"])
                    # 先生成 JSON 再拼接 SSE，兼容 Python 3.10/3.11 的 f-string 语法。
                    data = _json.dumps({
                        'run_id': event.run_id, 'seq': event.seq, 'kind': event.kind.value,
                        'step': event.step, 'data': {key: event.data[key]
                            for key in EVENT_FIELDS[event.kind.value]
                            if key in event.data and not (managed and key == "name")},
                    }, ensure_ascii=False, default=str)
                    yield f"data: {data}\n\n"

        class ObservedStream(StreamingResponse):
            async def __call__(self, scope, receive, send):
                """Reserve the correlation before sending headers, including on disconnect."""
                with observe(request, context) as result:
                    try:
                        async with aclosing(self.body_iterator):
                            await super().__call__(scope, receive, send)
                    finally:
                        result.update(receipt)

        response = ObservedStream if managed and request.correlation_id else StreamingResponse
        return response(event_source(), media_type="text/event-stream")

    @app.get("/health")
    async def health() -> Any:
        # 配置健康检查：不触发付费模型请求（模型连通性不在 health 内验证）。
        return JSONResponse({
            "ok": True,
            "version": "3",
            "workflows": sorted(runner.workflows),
            "fallback_owner": runner.fallback_owner,
            "max_active_runs": max_active,
            **({"tool_chat_versions": [TOOL_VERSION], "tool_chat_protocols": ["openai_chat"]} if managed else {}),
        })

    @app.post("/runs/cancel/{run_id}")
    async def cancel(run_id: str) -> Any:
        outcome = runner.cancel(run_id)
        return JSONResponse(outcome)

    app.state.runner = runner
    return app
