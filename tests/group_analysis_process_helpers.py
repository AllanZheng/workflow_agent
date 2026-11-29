"""进程测试启动器：隔离环境、独立日志、关闭时仅回收自己创建的进程。"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@contextmanager
def process(command, cwd, env, log_path):
    """后台子进程不打开可见终端，输出保留到用例自己的文件。"""
    with log_path.open('w', encoding='utf8') as log:
        child = subprocess.Popen([str(p) for p in command], cwd=cwd, env=env, stdout=log, stderr=log,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=8)


def wait_health(url, child, log_path):
    deadline = time.monotonic() + 25
    with httpx.Client(trust_env=False, timeout=1) as client:
        while time.monotonic() < deadline:
            if child.poll() is not None:
                break
            try:
                if client.get(url + '/health').status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(.05)
    raise AssertionError(f'process not healthy: {url}\n{log_path.read_text(encoding="utf8")[-4000:]}')


@contextmanager
def stack(installed, directory, *, limit=1000, model='protocol-model', token='test-token', mcp_url=None, limits=None):
    """模拟上游，但原生制品和 MCP 服务都通过实际进程与协议运行。"""
    assert (ROOT / 'configs/group-analysis.native.json').is_file(), 'standalone profile missing'
    env = {k: v for k, v in os.environ.items() if not k.startswith(('IT_', 'AGENT_PLATFORM_', 'FRAMEWORK_'))}
    env.pop('PYTHONPATH', None)
    env.update({'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1', 'NO_PROXY': '127.0.0.1,localhost'})
    mock_port, mcp_port, native_port = free_port(), free_port(), free_port()
    mock_url, native_url = f'http://127.0.0.1:{mock_port}', f'http://127.0.0.1:{native_port}'
    env.update({'MODEL_BASE_URL': mock_url+'/v1', 'MODEL_API_KEY': 'test-key', 'MODEL_NAME': model,
                'IM_BASE_URL': mock_url, 'IM_MCP_URL': mcp_url or f'http://127.0.0.1:{mcp_port}/mcp/',
                'IM_MCP_HEADERS_JSON': json.dumps({'Authorization': 'Bearer '+token}),
                'IM_TOOLS_MCP_TOKEN': token, 'IM_TOOLS_MCP_HOST': '127.0.0.1',
                'IM_TOOLS_MCP_PORT': str(mcp_port), 'IM_TOOLS_MAX_ANALYSIS_MESSAGES': str(limit)})
    config = directory/'config.json'
    profile = json.loads((ROOT/'configs/group-analysis.native.json').read_text(encoding='utf8'))
    profile['profiles'][profile['default_profile']]['limits'].update(limits or {})
    config.write_text(json.dumps(profile), encoding='utf8')
    mock_log, mcp_log, native_log = (directory/(name+'.log') for name in ('mock','mcp','native'))
    with process([sys.executable, ROOT/'tests/group_analysis_protocol_server.py', '--port', mock_port], directory, env, mock_log) as mock:
        wait_health(mock_url, mock, mock_log)
        with process([sys.executable, '-m', 'services.im_tools_mcp'], ROOT, env, mcp_log) as mcp:
            wait_health(f'http://127.0.0.1:{mcp_port}', mcp, mcp_log)
            with process([installed['flowagent'], 'serve', '--config', config, '--host', '127.0.0.1', '--port', native_port], directory, env, native_log) as native:
                wait_health(native_url, native, native_log)
                yield {'url': native_url, 'mock_url': mock_url, 'config': config, 'env': env,
                       'mcp_log': mcp_log, 'native_log': native_log, 'native': native,
                       'processes': [mock, mcp, native]}


def request_payload():
    return {'workflow': 'group_analysis', 'inputs': {
        'message': '分析本群2026年11月20日到2026年11月21日，按风险类、建议类统计',
        'analysis_target': {'conversation_id': 42}}}


def parse_events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith('data: ')]
