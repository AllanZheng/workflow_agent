"""im REST 客户端：会话列表/详情 + 消息游标翻页（只读）。

零改 im 代码（D15）：只调既有公网接口，凭据用调用方注入的 Bearer 令牌。
每次请求级新建 httpx 客户端（与 McpEdgeClient 同款"不复用连接"哲学）。

错误语义（技术方案 §3）：所有失败都归一为 ImError(code)，code 取值：
  - im_unreachable：网络/超时/5xx —— 上游不可达或不可用；
  - im_unauthorized：401/403 —— 令牌无效或无权限；
  - group_not_found：会话不存在（404）或当前用户不是成员（403 归并到 unauthorized，
    由 im 的语义决定，这里对 /conversations/{id} 的 403 视为不可见 -> group_not_found）；
  - im_error：其余非预期响应（含响应体形状异常）。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx


class ImError(RuntimeError):
    """im 调用失败；对外只暴露稳定错误码，绝不携带令牌或响应原文。"""

    # 初始化对象状态并建立所需依赖。
    # English: Initialize object state and required dependencies.
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


#: 单页消息条数（im 接口上限 100）
MESSAGE_PAGE_SIZE = 100
#: 会话列表单页条数（im 接口上限 100）
CONVERSATION_PAGE_SIZE = 100
#: 指定会话的路径（/conversations/{id} 或 /conversations/{id}/messages），
#: 用于把这类路径上的 403 归并为 group_not_found
_SPECIFIC_CONVERSATION_RE = re.compile(r"/conversations/\d+")


@dataclass(frozen=True)
class MessagePage:
    """保留翻页结束信号，不能由页数猜测是否取完。"""

    items: list[dict[str, Any]]
    has_more: bool


class ImClient:
    """请求级 im REST 客户端；用完必须 aclose（或用 async with）。"""

    # 初始化对象状态并建立所需依赖。
    # English: Initialize object state and required dependencies.
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout_seconds,
        )
        self._owns_client = client is None

    # 处理`aenter`相关逻辑。
    # English: Enter the asynchronous context and return its resource.
    async def __aenter__(self) -> ImClient:
        return self

    # 处理`aexit`相关逻辑。
    # English: Exit the asynchronous context and release its resource.
    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    # 异步关闭当前连接并释放相关资源。
    # English: Handle aclose operations.
    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # 执行获取对应的流程。
    # English: Return the current operation.
    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            response = await self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise ImError("im_unreachable", "无法连接 im 服务") from exc
        if response.status_code in (401, 403):
            # 指定会话的 403 = 当前身份看不到该会话，与 404 同语义；
            # 会话列表等入口的 401/403 才是令牌/权限问题
            if response.status_code == 403 and _SPECIFIC_CONVERSATION_RE.search(path):
                raise ImError("group_not_found", "会话不存在或不可见")
            raise ImError("im_unauthorized", "im 令牌无效或无权限")
        if response.status_code == 404:
            raise ImError("group_not_found", "会话不存在")
        if response.status_code >= 500:
            raise ImError("im_unreachable", "im 服务内部错误")
        if response.status_code != 200:
            raise ImError("im_error", f"im 返回非预期状态码 {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise ImError("im_error", "im 返回非 JSON 响应") from exc

    # English: Handle iter group conversations operations.
    async def iter_group_conversations(
        self, *, max_pages: int = 10
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """按页遍历当前用户的会话列表（新 -> 旧），每页 yield 原始 items。"""
        for page in range(1, max_pages + 1):
            payload = await self._get(
                "/conversations/",
                {"page": page, "page_size": CONVERSATION_PAGE_SIZE},
            )
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ImError("im_error", "会话列表响应形状异常")
            yield [item for item in items if isinstance(item, dict)]
            if not payload.get("has_more"):
                return

    # 附件元数据（文件名/大小/类型）；访问规则由 im 的附件权限判断，403/404 都视为不可访问。
    # English: Attachment metadata; 403/404 mean the caller cannot access it.
    async def get_attachment(self, attachment_id: int) -> dict[str, Any]:
        try:
            response = await self._client.get(f"/attachments/{attachment_id}")
        except httpx.HTTPError as exc:
            raise ImError("im_unreachable", "无法连接 im 服务") from exc
        if response.status_code in (403, 404):
            raise ImError("attachment_forbidden", "附件不存在或无权访问")
        if response.status_code == 401:
            raise ImError("im_unauthorized", "im 令牌无效或无权限")
        if response.status_code != 200:
            raise ImError("im_unreachable" if response.status_code >= 500 else "im_error",
                          f"im 返回非预期状态码 {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ImError("im_error", "im 返回非 JSON 响应") from exc
        if not isinstance(payload, dict):
            raise ImError("im_error", "附件元数据响应形状异常")
        return payload

    # 流式下载附件到本地文件，超过 max_bytes 立即中止并返回 False（文件已删除）。
    # English: Stream an attachment to disk, aborting beyond max_bytes.
    async def download_attachment(self, attachment_id: int, destination, *, max_bytes: int) -> bool:
        try:
            async with self._client.stream("GET", f"/attachments/{attachment_id}/download") as response:
                if response.status_code in (403, 404):
                    raise ImError("attachment_forbidden", "附件不存在或无权访问")
                if response.status_code == 401:
                    raise ImError("im_unauthorized", "im 令牌无效或无权限")
                if response.status_code != 200:
                    raise ImError("im_unreachable" if response.status_code >= 500 else "im_error",
                                  f"im 返回非预期状态码 {response.status_code}")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return False
                written = 0
                with open(destination, "wb") as handle:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if written > max_bytes:
                            break
                        handle.write(chunk)
                if written > max_bytes:
                    import os
                    os.unlink(destination)
                    return False
                return True
        except httpx.HTTPError as exc:
            raise ImError("im_unreachable", "无法连接 im 服务") from exc

    # English: Return conversation.
    async def get_conversation(self, conversation_id: int) -> dict[str, Any]:
        """会话详情（含成员昵称映射所需 members，detail=True 才带 nickname）。"""
        payload = await self._get(f"/conversations/{conversation_id}")
        if not isinstance(payload, dict):
            raise ImError("im_error", "会话详情响应形状异常")
        return payload

    # English: Handle iter message pages operations.
    async def iter_message_pages(
        self,
        conversation_id: int,
        *,
        max_pages: int = 100,
        page_size: int = MESSAGE_PAGE_SIZE,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """从最新一页开始向更老方向翻页（before_id 游标），页内按 id 升序。

        im 接口语义：默认页=最新一页，items 升序返回；before_id=当前页最老消息
        id 继续取更老一页；has_more 表示仍存在更老消息。
        """
        # 保留旧消费者的 list 契约；V3 固定取数直接消费元数据版本。
        async for page in self.iter_message_page_records(conversation_id, max_pages=max_pages, page_size=page_size):
            yield page.items

    async def iter_message_page_records(
        self, conversation_id: int, *, max_pages: int = 100, page_size: int = MESSAGE_PAGE_SIZE,
    ) -> AsyncIterator[MessagePage]:
        """按 ID 游标分页，但不假定消息创建时间也严格单调。"""
        before_id: int | None = None
        for _ in range(max_pages):
            params: dict[str, Any] = {"page_size": page_size}
            if before_id is not None:
                params["before_id"] = before_id
            payload = await self._get(
                f"/conversations/{conversation_id}/messages", params
            )
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ImError("im_error", "消息列表响应形状异常")
            if any(not isinstance(item, dict) for item in items):
                raise ImError('im_error', '消息列表包含非对象条目，不能确认窗口完整性')
            page = items
            if type(payload.get('has_more')) is not bool:
                raise ImError('im_error', '消息列表 has_more 必须为布尔值，无法证明分页已结束')
            has_more = payload['has_more']
            yield MessagePage(items=page, has_more=has_more)
            if not has_more or not page:
                return
            cursor = page[0].get('id')
            if type(cursor) is not int or cursor < 1 or (before_id is not None and cursor >= before_id):
                raise ImError('im_error', '消息分页游标未前进或缺少有效 id')
            before_id = cursor
