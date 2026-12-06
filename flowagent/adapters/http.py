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
from contextlib import aclosing
from urllib.parse import urlsplit
from typing import Any

from flowagent.app import build_managed_context, build_runner
from flowagent.clients.text_protocols import TEXT_PROTOCOLS, TextConnection
from flowagent.config import load_profile_config, request_model_source, select_profile
from flowagent.core.context import RunContext
from flowagent.core.contracts import RunInput


def package_fingerprint() -> str:
    """给验收关联运行代码，不把健康检查误当成外部业务连通性证明。"""
    import hashlib
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    modules = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*.py')}
    return hashlib.sha256(json.dumps(modules, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def build_http_app(settings: dict[str, Any]) -> Any:
    """settings: {config_path, profile_name?, fallback_owner?}；返回 FastAPI 实例。"""
    try:
        from fastapi import FastAPI, HTTPException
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
    runner = build_runner(profile, fallback_owner=settings.get("fallback_owner", "local"))
    max_active = int(profile.get("max_active_runs", config.get("max_active_runs", 8)))
    admission = asyncio.Semaphore(max_active)
    app = FastAPI(title="flowagent native", version="3")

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
        if not managed:
            return None
        connection = payload.get("model_connection")
        if not isinstance(connection, dict):
            raise HTTPException(422, "managed chat requires model_connection")
        protocol, auth_mode = connection.get("protocol"), connection.get("auth_mode")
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
        if auth_mode == "api_key" and (not isinstance(key, str) or not key or "\r" in key or "\n" in key):
            raise HTTPException(422, "invalid API Key for managed connection")
        if auth_mode == "api_key":
            try:
                key.encode("ascii")
            except UnicodeError:
                raise HTTPException(422, "invalid API Key for managed connection") from None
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
        return build_managed_context(model_connection, system=system, streaming=streaming, remaining_ms=remaining_ms)


    @app.post("/runs")
    async def runs(payload: dict[str, Any]) -> Any:
        request = _parse_run_input(payload)
        if admission.locked():
            raise HTTPException(status_code=429, detail="max active runs reached")
        async with admission:
            result = await runner.run(request, context=_managed_context(payload, streaming=False))
        return result.to_public_dict()

    @app.post("/runs/stream")
    async def runs_stream(payload: dict[str, Any]) -> Any:
        request = _parse_run_input(payload)
        if admission.locked():
            raise HTTPException(status_code=429, detail="max active runs reached")

        context = _managed_context(payload, streaming=True)

        async def event_source() -> Any:
            # SSE 建立后不再改变 HTTP 状态；准入在流内以非阻塞方式等待。
            async with admission, aclosing(runner.stream(request, context=context)) as events:
                import json as _json

                async for event in events:
                    # 先生成 JSON 再拼接 SSE，兼容 Python 3.10/3.11 的 f-string 语法。
                    data = _json.dumps({
                        'run_id': event.run_id, 'seq': event.seq, 'kind': event.kind.value,
                        'step': event.step, 'data': event.data,
                    }, ensure_ascii=False, default=str)
                    yield f"data: {data}\n\n"

        return StreamingResponse(event_source(), media_type="text/event-stream")

    @app.get("/health")
    async def health() -> Any:
        # 配置健康检查：不触发付费模型请求（模型连通性不在 health 内验证）。
        from flowagent import __version__

        return JSONResponse({
            'package_version': __version__, 'package_fingerprint': package_fingerprint(),
            "ok": True,
            "version": "3",
            "workflows": sorted(runner.workflows),
            "fallback_owner": runner.fallback_owner,
            "max_active_runs": max_active,
        })

    @app.post("/runs/cancel/{run_id}")
    async def cancel(run_id: str) -> Any:
        outcome = runner.cancel(run_id)
        return JSONResponse(outcome)

    app.state.runner = runner
    return app
