"""ENT-01～05：从安装制品穿过实际模型、MCP、IM 协议。"""
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.group_analysis_process_helpers import parse_events, request_payload, stack
from tests.native_installation_helpers import run_command

pytestmark = pytest.mark.process


@pytest.fixture
def running(installed_wheel, tmp_path):
    with stack(installed_wheel, tmp_path) as active:
        yield active


def check_result(result):
    assert result['status'] == 'completed', result
    analysis = result['output']['analysis_result']
    assert analysis['conversation_id'] == 42
    assert analysis['requested_window'] == {'start': '2026-11-20T00:00:00+08:00', 'end_exclusive': '2026-11-22T00:00:00+08:00'}
    assert len(analysis['received_refs']) == len(analysis['assignments']) == 30
    assert analysis['statistics']['total_messages'] == 30
    assert [row['count'] for row in analysis['statistics']['categories']] == [15, 15]
    assert result['usage']['mcp_attempts'] == 1 and result['usage']['model_requests'] == 2


def test_cli_json_input_reaches_real_fixed_tool(running, installed_wheel, tmp_path):
    request = tmp_path/'request.json'
    request.write_text(json.dumps(request_payload(), ensure_ascii=False), encoding='utf8')
    result = run_command([str(installed_wheel['flowagent']), 'run', '--config', str(running['config']),
                          '--input-file', str(request)], cwd=tmp_path, env_extra=running['env'])
    assert result.returncode == 0, result.stderr
    check_result(json.loads(result.stdout))
    assert 'group_analysis_input' in running['mcp_log'].read_text(encoding='utf8')


def test_http_and_sse_use_installed_runner_and_contiguous_events(running):
    with httpx.Client(trust_env=False, timeout=40) as client:
        result = client.post(running['url']+'/runs', json=request_payload())
        assert result.status_code == 200
        check_result(result.json())
        response = client.post(running['url']+'/runs/stream', json=request_payload())
        events = parse_events(response.text)
        assert [event['seq'] for event in events] == list(range(len(events)))
        assert events[0]['kind'] == 'run.started'
        assert len({event['run_id'] for event in events}) == 1
        finished = [event for event in events if event['kind'] == 'run.finished']
        assert len(finished) == 1
        check_result(finished[0]['data']['result'])
        calls = client.get(running['mock_url']+'/calls').json()
        assert len([call for call in calls if call['kind'] == 'model']) == 4


def test_needs_input_and_invalid_envelope_do_not_call_business_tools(running):
    with httpx.Client(trust_env=False, timeout=20) as client:
        payload = request_payload()
        payload['inputs'].pop('analysis_target')
        result = client.post(running['url']+'/runs', json=payload).json()
        assert result['status'] == 'needs_input' and result['usage']['model_requests'] == 0
        assert client.post(running['url']+'/runs', json={'inputs': []}).status_code == 422
        assert client.get(running['mock_url']+'/calls').json() == []


def test_partial_cli_zero_does_not_mean_full_business_success(installed_wheel, tmp_path):
    with stack(installed_wheel, tmp_path, limit=10) as running:
        result = run_command([str(installed_wheel['flowagent']), 'run', '--config', str(running['config']),
                              '--input', json.dumps(request_payload(), ensure_ascii=False)], cwd=tmp_path, env_extra=running['env'])
        assert result.returncode == 0, result.stderr
        body = json.loads(result.stdout)
        assert body['status'] == 'partial'
        analysis = body['output']['analysis_result']
        assert analysis['coverage']['classified'] == 10 and analysis['coverage']['upstream']['fetched_unique'] == 30
        assert analysis['partial_reasons'] == ['message_limit']


def test_stream_cancel_has_one_terminal_and_no_success(installed_wheel, tmp_path):
    with stack(installed_wheel, tmp_path, model='delayed-model') as running:
        with httpx.Client(trust_env=False, timeout=20) as client:
            with client.stream('POST', running['url']+'/runs/stream', json=request_payload()) as response:
                lines = response.iter_lines()
                first = next(line for line in lines if line.startswith('data: '))
                start = json.loads(first[6:])
                cancelled = client.post(running['url']+'/runs/cancel/'+start['run_id']).json()
                assert cancelled['cancelled'] is True
                events = [json.loads(line[6:]) for line in lines if line.startswith('data: ')]
                finished = [event for event in events if event['kind'] == 'run.finished']
                assert len(finished) == 1 and finished[0]['data']['result']['status'] == 'cancelled'


def test_concurrent_calls_keep_taxonomies_separate_and_health_is_free(running):
    with httpx.Client(trust_env=False, timeout=40) as client:
        assert client.get(running['url']+'/health').status_code == 200
        assert client.get(running['mock_url']+'/calls').json() == []

        def invoke(taxonomy):
            request = request_payload()
            # 固定日期避免运行日期改变后失去测试语料。
            request['inputs']['message'] = '分析本群2026年11月20日到2026年11月21日，按'+taxonomy+'统计'
            return client.post(running['url']+'/runs', json=request).json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(invoke, ['风险类、建议类', '问题类、讨论类']))
    for result, names in zip(results, [['风险类', '建议类'], ['问题类', '讨论类']], strict=True):
        assert result['status'] == 'completed'
        assert [row['name'] for row in result['output']['analysis_result']['statistics']['categories']] == names
        assert result['usage']['model_requests'] == 2 and result['usage']['mcp_attempts'] == 1


def test_owned_processes_are_reaped_on_exit(installed_wheel, tmp_path):
    with stack(installed_wheel, tmp_path) as running:
        children = running['processes']
        assert all(child.poll() is None for child in children)
    assert all(child.poll() is not None for child in children)


def test_installed_service_respects_total_deadline(installed_wheel, tmp_path):
    with stack(installed_wheel, tmp_path, model='delayed-model',
               limits={'deadline_ms': 1500, 'main_deadline_ms': 1000, 'fallback_timeout_ms': 500}) as running:
        result = httpx.post(running['url']+'/runs', json=request_payload(), timeout=10, trust_env=False).json()
    assert result['status'] == 'failed'
    assert result['error']['code'] in ('DEADLINE_EXCEEDED', 'FALLBACK_FAILED')


def test_acceptance_driver_checks_installed_bytes_and_seals_evidence(running, installed_wheel, tmp_path, monkeypatch):
    from scripts.group_analysis_acceptance import run_case
    import scripts.group_analysis_acceptance as driver
    from tests.test_group_analysis_acceptance import golden_case

    manifest, source, _, _ = golden_case()
    manifest_path = tmp_path/'manifest.json'
    manifest_path.write_text(json.dumps(manifest), encoding='utf8')
    # 只在本协议测试替换外部数据预取；实际 native/MCP/模型进程仍完全贯通。
    monkeypatch.setattr(driver, 'collect_source', lambda *args: source)
    output = tmp_path/'acceptance/http-1'
    report = run_case(config=running['config'], manifest_path=manifest_path, wheel=installed_wheel['wheel'],
                      output=output, entry='http', expectation='complete', receipts_path=tmp_path,
                      base_url=running['url'], env=running['env'])
    assert report['ok'], report
    assert report['checks']['artifact_fingerprint'] is True
    assert (output/'mcp.snapshot.log').is_file()
    assert 'mcp.log' not in report['artifact_sha256']


def test_mcp_connection_failure_keeps_specific_network_cause(installed_wheel, tmp_path):
    from tests.group_analysis_process_helpers import free_port

    with stack(installed_wheel, tmp_path, mcp_url=f'http://127.0.0.1:{free_port()}/mcp/') as running:
        result = httpx.post(running['url']+'/runs', json=request_payload(), timeout=30, trust_env=False).json()
        records = [json.loads(line) for line in running['native_log'].read_text(encoding='utf8').splitlines() if line.startswith('{')]
    assert result['status'] in ('degraded', 'failed')
    assert any(r.get('event') == 'mcp_discovery_failed' and r['cause_type'] in ('ConnectError', 'ConnectionRefusedError') for r in records), records
