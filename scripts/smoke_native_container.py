"""CON-01～03：独立 Compose 制品验收；只回收本次专用项目。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]


def _require(condition, message):
    """验收条件在普通和优化解释器中都必须执行。"""
    if not condition:
        raise RuntimeError(str(message))


def run_smoke(compose_file: Path, config: Path, output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    project = 'flowagent-v31-' + uuid.uuid4().hex[:10]
    env = {**os.environ, 'MODEL_BASE_URL': 'http://protocol-mock:8099/v1', 'MODEL_API_KEY': 'test-key',
           'MODEL_NAME': 'protocol-model', 'IM_BASE_URL': 'http://protocol-mock:8099',
           'IM_TOOLS_MCP_TOKEN': 'test-token', 'IM_MCP_HEADERS_JSON': '{"Authorization":"Bearer test-token"}',
           'CONFIG_FILE': str(config.resolve()), 'WORKFLOW_NATIVE_PORT': '0', 'IM_TOOLS_PORT': '0'}
    override = output / 'mock.compose.yml'
    override.write_text('services:\n  protocol-mock:\n    build:\n      context: '+json.dumps(ROOT.as_posix())+
                        '\n      dockerfile: tests/group_analysis_mock.Dockerfile\n', encoding='utf8')
    base = ['docker', 'compose', '-p', project, '-f', str(compose_file.resolve()), '-f', str(override.resolve())]
    report = {'ok': False, 'project': project, 'provenance': 'protocol-simulator', 'checks': {}}
    log_file = output / 'docker.log'

    def command(args, *, timeout=600, check=True):
        completed = subprocess.run([*base, *args], cwd=ROOT, env=env, capture_output=True,
                                   text=True, encoding='utf8', errors='replace', timeout=timeout, check=False)
        with log_file.open('a', encoding='utf8') as stream:
            stream.write(completed.stdout + completed.stderr)
        if check and completed.returncode:
            raise RuntimeError(f'docker compose {args[0]} failed ({completed.returncode}): {completed.stderr[-2000:]}')
        return completed

    def request(path, payload=None):
        script = (
            "import json,urllib.request,sys; "
            "body=None if sys.argv[2]=='null' else sys.argv[2].encode('utf8'); "
            "r=urllib.request.Request('http://127.0.0.1:8080'+sys.argv[1],data=body,headers={'Content-Type':'application/json'}); "
            "print(urllib.request.urlopen(r,timeout=100).read().decode('utf8'))"
        )
        result = command(['exec', '-T', 'workflow', 'python', '-c', script, path,
                          json.dumps(payload, ensure_ascii=False)], timeout=120, check=False)
        if result.returncode:
            raise RuntimeError('container HTTP request failed: ' + result.stderr[-1500:])
        return result.stdout

    try:
        command(['config', '--quiet'])
        report['checks']['CON-01-config'] = True
        command(['up', '-d', '--build'])
        deadline = time.monotonic() + 60
        while True:
            try:
                _require(json.loads(request('/health'))['ok'], '原生服务健康检查未通过')
                break
            except (RuntimeError, AssertionError, json.JSONDecodeError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.2)
        payload = {'workflow': 'group_analysis', 'inputs': {
            'analysis_target': {'conversation_id': 42},
            'message': '分析本群2026年11月20日到2026年11月21日，按风险类、建议类统计'}}
        result = json.loads(request('/runs', payload))
        (output / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
        _require(result['status'] == 'completed', result)
        _require(result['output']['analysis_result']['statistics']['total_messages'] == 30, '群分析未返回 30 条分类结果')
        _require(result['usage']['model_requests'] == 2 and result['usage']['mcp_attempts'] == 1, '模型或 MCP 调用数不符合预期')
        events = [json.loads(line[6:]) for line in request('/runs/stream', payload).splitlines() if line.startswith('data: ')]
        _require([e['seq'] for e in events] == list(range(len(events))), 'SSE 事件序号不连续')
        _require(len([e for e in events if e['kind'] == 'run.finished']) == 1, 'SSE 应有且仅有一个终态')
        _require(events[-1]['data']['result']['status'] == 'completed', 'SSE 群分析未完成')
        report['checks']['CON-02-business'] = True
        receipt = command(['logs', '--no-color', 'im-tools-mcp']).stdout
        _require('group_analysis_input' in receipt, '缺少 IM 取数回执')
        command(['stop', 'im-tools-mcp'])
        failure = json.loads(request('/runs', payload))
        _require(failure['status'] in ('failed', 'degraded'), failure)
        _require(failure['recovery']['primary_error']['code'] == 'CAPABILITY_UNAVAILABLE', 'MCP 断连未保留能力不可用错误')
        report['checks']['CON-03-unavailable'] = True
        report['ok'] = True
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        print(report['error'], file=sys.stderr)
    finally:
        # 随机项目名属于本进程；不触及用户现有 Compose 服务或卷。
        try:
            command(['logs', '--no-color'], check=False)
            cleanup = command(['down', '--remove-orphans'], check=False)
            if cleanup.returncode:
                report['ok'] = False
                report['cleanup_error'] = cleanup.stderr[-1000:]
        except Exception as error:
            report['ok'] = False
            report['cleanup_error'] = str(error)
        (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose-file', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = run_smoke(args.compose_file, args.config, args.output)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
