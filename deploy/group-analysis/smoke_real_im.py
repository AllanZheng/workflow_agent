"""真实 IM MCP 固定取数冒烟：不调用旧引擎，不发送或修改群消息。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from flowagent.clients.mcp import McpServerConfig, McpSession  # noqa: E402


async def main() -> int:
    # 必须显式指定实际群 ID，避免模糊搜索后误选目标。
    target = int(os.environ['SMOKE_CONVERSATION_ID'])
    if target < 1:
        raise ValueError('SMOKE_CONVERSATION_ID must be positive')
    config = McpServerConfig(name='im', url_env='IM_MCP_URL', headers_env='IM_MCP_HEADERS_JSON',
                             allowed_tools=['fetch_group_analysis_input'])
    arguments = {'conversation_id': target, 'days': 7}
    async with McpSession(config) as client:
        tools = await client.list()
        if not any(tool.name == 'im__fetch_group_analysis_input' for tool in tools):
            raise ValueError('fixed fetch tool is unavailable')
        result = await client.call('im__fetch_group_analysis_input', arguments)
    if result.status != 'success' or not isinstance(result.value, dict):
        print(f'fixed fetch failed: {result.status} {result.message}', file=sys.stderr)
        return 1
    value = result.value
    print(json.dumps({key: value.get(key) for key in ('conversation_id', 'window', 'status', 'counts', 'partial_reasons')}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(asyncio.run(main()))
    except (KeyError, ValueError) as error:
        print(f'[配置错误] {error}', file=sys.stderr)
        raise SystemExit(2) from error
