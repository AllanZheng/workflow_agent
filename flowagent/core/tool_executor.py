"""共享工具执行器。先核验整个决策批次并预占额度，再在锁外按序派发。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
import logging
import secrets
from typing import TYPE_CHECKING

from referencing.exceptions import Unresolvable

from .context import BudgetExceeded, RunContext, await_capability, await_remote_tool
from .contracts import ErrorCode, EventKind, FlowAgentCoreError, RunResult, ToolResultData
from .tool_schema import compile_schema, strict_object

if TYPE_CHECKING:
    from .agent import ToolRegistry

LOG = logging.getLogger("flowagent.agent")
TOOL_RESULT_CHARS = 12_000


@dataclass
class _Item:
    """每项独立标记预占和派发；Skill 缓存命中与普通本地工具不占用远程额度。"""

    model_id: str
    name: str
    arguments: dict
    remote: bool
    reserved: bool
    skill_id: str | None = None
    dispatched: bool = False
    call_ref: str | None = None

    def key(self) -> str:
        """按工具身份与规范 JSON 判定相同输入。"""
        return self.name + "|" + json.dumps(self.arguments, ensure_ascii=False, sort_keys=True)


def _tool_content(result: ToolResultData) -> str:
    """将原生工具的错误或未知结果明确告知模型。"""
    if result.status == "success":
        value = result.value
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    prefix = "[TOOL UNKNOWN] 结果不明，请勿假设成功" if result.status == "unknown" else "[TOOL ERROR]"
    return f"{prefix} {result.message or result.error_code or result.status}"


def has_evidence(value) -> bool:
    """空集合、失败封装和单纯 ACK 不算命中，数字零和布尔型业务值仍是有效数据。"""
    containers = ("data", "items", "rows", "results", "records", "hits", "documents", "value", "result")
    metadata = {"ok", "success", "found", "status", "message", "error", "count", "total", "cursor"}
    # 数组或对象本身不能证明命中。只认可至少一条有效业务数据，忽略空行和错误行。
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            if (item.get("error") or any(item.get(k) is False for k in ("ok", "success", "found"))
                    or item.get("status") in ("error", "failed", "empty", "unknown", "not_found", "canceled")):
                continue
            key = next((name for name in containers if name in item), None)
            if key is not None:
                pending.append(item[key])
            else:
                pending.extend(v for k, v in item.items() if k not in metadata)
        elif item is not None and (not isinstance(item, str) or item.strip()):
            return True
    return False


class ToolExecutor:
    """在一次运行内复用编译后的目录、缓存与重复守卫。"""

    def __init__(self, registry: ToolRegistry, schemas: list[dict], *, duplicate_guard: bool):
        """目录中的同名碰撞不能由注册顺序决定。"""
        self.registry = registry
        self.duplicate_guard = duplicate_guard
        self._seen: set[str] = set()
        self._progress: dict[str, tuple[bytes, int]] = {}
        self._validators = {}
        for schema in schemas:
            fn = schema["function"]
            if fn["name"] in self._validators:
                raise FlowAgentCoreError(ErrorCode.CAPABILITY_UNAVAILABLE, "ambiguous tool name")
            try:
                self._validators[fn["name"]] = compile_schema(fn["parameters"])
            except ValueError:
                raise FlowAgentCoreError(ErrorCode.CAPABILITY_UNAVAILABLE, "invalid tool schema") from None

    def _check_access(self, name: str):
        """可撤销授权在批次准入和每次派发的最后一刻各检查一次。"""
        if self.registry.traced is not None and not self.registry.traced.allows(name):
            raise FlowAgentCoreError(ErrorCode.AUTHORIZATION_DENIED, "tool_not_allowed",
                                     upstream_code="tool_not_allowed")

    def _prepare(self, calls: list[dict]) -> list[_Item]:
        """逐项校验原始 JSON；预计算不重复的未缓存 Skill 数，不做任何外呼。"""
        prepared, loads, keys = [], set(self.registry.loaded_skills), set()
        for call in calls:
            name = call.get("name")
            if not isinstance(name, str) or name not in self._validators:
                raise ValueError("未知工具，请只使用提供的工具列表")
            local = self.registry.local.get(name)
            if local and local.terminal and len(calls) > 1:
                raise ValueError("终端工具必须单独调用")
            raw = call.get("arguments")
            try:
                if isinstance(raw, dict):
                    raw = json.dumps(raw, allow_nan=False)
                arguments = strict_object(raw)
                valid = self._validators[name].is_valid(arguments)
            except (ValueError, TypeError, RecursionError, Unresolvable):
                valid = False
            if not valid:
                raise ValueError("工具参数不是合法 JSON 对象或不符合 Schema")
            skill = name == "load_skill" and self.registry.skills is not None
            remote = not local and not skill
            if remote:
                self._check_access(name)
            skill_id = arguments.get("skill_id") if skill else None
            item = _Item(call["id"], name, arguments, remote, remote or (skill and skill_id not in loads), skill_id)
            if skill:
                loads.add(skill_id)
            elif self.duplicate_guard:
                key = item.key()
                if key in self._seen or key in keys:
                    raise FlowAgentCoreError(ErrorCode.DUPLICATE_TOOL_CALL, "duplicate effective call")
                keys.add(key)
            prepared.append(item)
        for item in prepared:
            self._check_progress(item)
        self._seen.update(keys)
        return prepared

    def _check_progress(self, item):
        """同一授权目录与规范参数连续返回相同数据时，不发出第三次重复读取。"""
        if self.registry.traced and self._progress.get(item.key(), (None, 0))[1] >= 2:
            raise FlowAgentCoreError(ErrorCode.DUPLICATE_TOOL_CALL, "unchanged_tool_result")

    def _traced_content(self, item, result):
        """比较未截断结果的稳定摘要，给模型的内容则有界且带可信来源。"""
        raw = json.dumps(result.value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        key = item.key()
        previous, count = self._progress.get(key, (None, 0))
        self._progress[key] = (digest, count + 1 if digest == previous else 1)
        if not has_evidence(result.value):
            result.status = "empty"
            return None, "[TOOL EMPTY] 本次没有命中资料，不能编造数据或来源。"
        source = "src_" + item.call_ref
        if len(raw) > TOOL_RESULT_CHARS:
            # 先保留短字段，不能让一个超长正文挤掉后面的数值、单位和记录 ID。
            fields = [(k, json.dumps(v, ensure_ascii=False, separators=(",", ":"))) for k, v in result.value.items()]
            fields.sort(key=lambda pair: len(pair[0]) + len(pair[1]))
            prefix = ", ".join(f"{json.dumps(k, ensure_ascii=False)}:{v}" for k, v in fields)
            raw = "{" + prefix[:TOOL_RESULT_CHARS] + "…(truncated)"
        return source, f"[{source}] {raw}"

    def _record(self, ctx: RunContext, item: _Item, result: ToolResultData, source_ref=None):
        """保留原有规范名供业务知识状态判定，回执另存两个不同 ID。"""
        canonical = item.name
        resolver = getattr(self.registry.remote, "remote_name", None)
        if item.remote and callable(resolver):
            try:
                canonical = str(resolver(item.name) or item.name)
            except Exception:
                LOG.warning("tool name resolution failed run=%s", ctx.run_id)
        ctx.record_tool(item.name, item.arguments, result, remote=item.remote, remote_name=canonical,
                        model_call_id=item.model_id, call_ref=item.call_ref, dispatched=item.dispatched,
                        source_ref=source_ref)
        ctx.emit(EventKind.TOOL_FINISHED, {"name": item.name, "status": result.status})

    async def _dispatch(self, ctx, item, loads):
        """额度已预占。发出前的取消不计费，发出后失联不退费。"""
        if not item.remote:
            if item.skill_id in loads:
                return loads[item.skill_id]

            async def invoke_local():
                """缓存命中不重复记账，同批加载失败也不隐式重试。"""
                ctx.check_cancel()
                if ctx.budget.remaining_main_ms() <= 0:
                    raise FlowAgentCoreError(ErrorCode.MAIN_DEADLINE_EXCEEDED, "main deadline exceeded")
                item.dispatched = item.skill_id is None or item.reserved
                return await self.registry.call_local(item.name, item.arguments, ctx)

            result = await await_capability(ctx, invoke_local())
            if item.skill_id is not None:
                loads[item.skill_id] = result
            return result

        def mark_dispatched():
            """与实际远程尝试计数同一调度点，不在创建协程时扣费。"""
            self._check_access(item.name)
            item.dispatched = True

        traced = self.registry.traced
        if traced is not None:
            item.call_ref = secrets.token_hex(8)

        def invoke_remote():
            """一次性选择协议，异常后不换方法重发。"""
            if traced is not None:
                return traced.call_traced(item.name, item.arguments, item.call_ref)
            return self.registry.remote.call(item.name, item.arguments)

        return await await_remote_tool(ctx, invoke_remote, on_dispatch=mark_dispatched)

    @asynccontextmanager
    async def _reserved(self, ctx: RunContext, batch: list[_Item]):
        """一次预占，所有正常、异常和取消出口只在这里结算一次。"""
        try:
            await ctx.budget.reserve_batch(sum(item.reserved for item in batch))
        except BudgetExceeded as exc:
            raise FlowAgentCoreError(ErrorCode.TOOL_BUDGET_EXCEEDED, str(exc)) from exc
        try:
            yield
        finally:
            refund = sum(item.reserved and not item.dispatched for item in batch)
            if refund:
                await ctx.budget.release_undispatched(refund)

    async def execute_one(self, ctx: RunContext, name: str, arguments: dict) -> ToolResultData:
        """仅执行固定任务点名的单项，由上层决定如何拼接业务结果。"""
        try:
            batch = self._prepare([{"id": "", "name": name, "arguments": arguments}])
        except ValueError as exc:
            return ToolResultData.error(str(exc), ErrorCode.TOOL_ARGUMENT_INVALID.value)
        async with self._reserved(ctx, batch):
            return await self._dispatch(ctx, batch[0], {})

    async def execute(self, ctx: RunContext, calls: list[dict], messages: list[dict]) -> RunResult | None:
        """整批拒绝时逐个 ID 回填。已开始的调用可能成功，不伪造跨工具事务。"""
        ctx.check_cancel()
        try:
            batch = self._prepare(calls)
        except (ValueError, FlowAgentCoreError) as exc:
            LOG.warning("tool_batch_rejected run_id=%s step=%s reason=%s", ctx.run_id, ctx.step, exc)
            for call in calls:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": f"[TOOL ERROR] {exc}"})
            if isinstance(exc, FlowAgentCoreError):
                raise
            return None
        loads = {}
        async with self._reserved(ctx, batch):
            for item in batch:
                ctx.check_cancel()
                self._check_progress(item)
                local = self.registry.local.get(item.name)
                terminal = local and local.terminal
                if terminal:
                    ctx.emit(EventKind.STEP_STARTED, {"terminal_tool": item.name})
                try:
                    result = await self._dispatch(ctx, item, loads)
                except (Exception, asyncio.CancelledError):
                    if item.dispatched:
                        self._record(ctx, item, ToolResultData.unknown("unknown"))
                    raise
                source = content = None
                if item.call_ref and result.status == "success":
                    source, content = self._traced_content(item, result)
                self._record(ctx, item, result, source)
                if item.call_ref and result.status not in ("success", "empty"):
                    if result.error_code == "tool_not_allowed":
                        raise FlowAgentCoreError(ErrorCode.AUTHORIZATION_DENIED, "tool_not_allowed",
                                                 upstream_code="tool_not_allowed")
                    code = "unknown" if result.status == "unknown" else "tool_failed"
                    raise FlowAgentCoreError(ErrorCode.MCP_TOOL_ERROR, code, upstream_code=code)
                if terminal:
                    if result.terminal is None:
                        raise FlowAgentCoreError(ErrorCode.INTERNAL_ERROR, "terminal tool returned no result")
                    ctx.emit(EventKind.STEP_FINISHED, {"terminal_tool": item.name,
                                                       "status": result.terminal.status.value})
                    return result.terminal
                messages.append({"role": "tool", "tool_call_id": item.model_id,
                                 "content": content if content is not None else _tool_content(result)})
        return None
