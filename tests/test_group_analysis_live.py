"""GA-L01～06：显式真实模型/IM 验收；缺环境失败，绝不全 skip 换绿。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import uuid

import pytest

from scripts.group_analysis_acceptance import load_manifest, run_case
from scripts.group_analysis_verifier import CASES
from tests.group_analysis_process_helpers import ROOT, free_port, process, wait_health

pytestmark = pytest.mark.live


@pytest.fixture(scope='session')
def live_settings():
    required = ('MODEL_BASE_URL', 'MODEL_API_KEY', 'MODEL_NAME', 'IM_BASE_URL',
                'IM_TOOLS_MCP_TOKEN', 'GROUP_ANALYSIS_ACCEPTANCE_MANIFEST')
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        pytest.fail('真实验收未运行，缺少配置 / live configuration missing: '+', '.join(missing), pytrace=False)
    manifest = Path(os.environ['GROUP_ANALYSIS_ACCEPTANCE_MANIFEST']).resolve()
    load_manifest(manifest)
    return dict(os.environ), manifest


@pytest.fixture(scope='session')
def live_artifact(live_settings, request):
    # 先检查真实条件，再构建最终包；未配置时不发起任何业务或模型请求。
    return request.getfixturevalue('installed_wheel')


@pytest.mark.parametrize('case_id', list(CASES))
def test_live_business_case(case_id, live_settings, live_artifact):
    parent_env, manifest = live_settings
    entry, expectation = CASES[case_id]
    output = Path(os.environ.get('GROUP_ANALYSIS_ACCEPTANCE_RUN_DIR', 'artifacts/live-business')).resolve()/case_id
    output.mkdir(parents=True, exist_ok=True)
    env = dict(parent_env)
    env.pop('PYTHONPATH', None)
    mcp_port, native_port = free_port(), free_port()
    mcp_url = f'http://127.0.0.1:{mcp_port}/mcp/'
    native_url = f'http://127.0.0.1:{native_port}'
    child_token = ('invalid-'+uuid.uuid4().hex) if case_id == 'im-unauthorized' else env['IM_TOOLS_MCP_TOKEN']
    env.update({'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1', 'IM_TOOLS_MCP_TOKEN': child_token,
                'IM_TOOLS_MCP_HOST': '127.0.0.1', 'IM_TOOLS_MCP_PORT': str(mcp_port),
                'IM_TOOLS_MAX_ANALYSIS_MESSAGES': '10' if expectation == 'partial' else '1000',
                'IM_TOOLS_MAX_ANALYSIS_CHARS': '120000',
                'IM_MCP_URL': f'http://127.0.0.1:{free_port()}/mcp/' if case_id == 'mcp-unreachable' else mcp_url,
                'IM_MCP_HEADERS_JSON': json.dumps({'Authorization': 'Bearer '+child_token})})
    config = ROOT/'configs/group-analysis.native.json'
    mcp_log, native_log = output/'mcp.log', output/'native.log'
    cause = {'im-unauthorized': 'im_unauthorized', 'mcp-unreachable': 'mcp_unreachable'}.get(case_id)
    with process([sys.executable, '-m', 'services.im_tools_mcp'], ROOT, env, mcp_log) as mcp:
        wait_health(f'http://127.0.0.1:{mcp_port}', mcp, mcp_log)
        with process([live_artifact['flowagent'], 'serve', '--config', config, '--host', '127.0.0.1', '--port', native_port],
                     output, env, native_log) as native:
            wait_health(native_url, native, native_log)
            # 源读取用父进程的有效令牌；只有被测业务进程使用负向测试令牌。
            driver_env = {**parent_env, **{k: env[k] for k in ('IM_MCP_URL', 'IM_MCP_HEADERS_JSON')},
                          'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}
            report = run_case(config=config, manifest_path=manifest, wheel=live_artifact['wheel'], output=output,
                              entry=entry, expectation=expectation, receipts_path=output, base_url=native_url,
                              expected_cause=cause, executable=str(live_artifact['flowagent']), case_id=case_id,
                              env=driver_env)
    assert report['ok'], report
