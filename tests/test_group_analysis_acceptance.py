"""ACC-01～05：验收必须拒绝假成功，预期值不复用业务统计实现。"""
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest


@pytest.fixture
def acceptance():
    name = 'scripts.group_analysis_acceptance'
    assert importlib.util.find_spec(name) is not None, 'acceptance executable has not been implemented'
    return importlib.import_module(name)


def golden_case():
    window = {'start': '2026-11-20T00:00:00+08:00', 'end_exclusive': '2026-11-22T00:00:00+08:00'}
    manifest = {'schema_version': 1, 'conversation_id': 42, 'window': window,
                'empty_window': {'start': '2026-11-18T00:00:00+08:00', 'end_exclusive': '2026-11-19T00:00:00+08:00'},
                'taxonomy': ['风险类', '建议类'], 'gold_labels': [
                    {'message_ref': f'm{i}', 'category': '风险类' if i % 2 else '建议类',
                     'critical': i in (1, 3, 5)} for i in range(1, 31)]}
    source = [{'id': i, 'message_ref': f'm{i}', 'timestamp': '2026-11-20T02:00:00+00:00',
               'text': '设备报警' if i % 2 else '建议巡检'} for i in range(1, 31)]
    refs = sorted(item['message_ref'] for item in source)
    analysis = {'conversation_id': 42, 'requested_window': window, 'effective_window': window,
                'window_start': window['start'], 'window_end_exclusive': window['end_exclusive'],
                'received_refs': refs, 'assignments': [{k: item[k] for k in ('message_ref', 'category')}
                                                    for item in manifest['gold_labels']],
                'failed_refs': [], 'report_refs': ['m1'], 'status': 'complete', 'partial_reasons': [],
                'statistics': {'total_messages': 30, 'categories': [
                    {'name': '风险类', 'count': 15, 'ratio': 50.0}, {'name': '建议类', 'count': 15, 'ratio': 50.0}]},
                'coverage': {'received_unique': 30, 'classified': 30, 'failed': 0, 'unprocessed': 0,
                             'unprocessed_detail': [], 'upstream': {'fetched_unique': 30, 'included': 30}}}
    result = {'run_id': 'native-1', 'status': 'completed', 'reply': '设备报警需要跟进，引用 m1',
              'output': {'analysis_result': analysis}, 'usage': {'model_requests': 2, 'mcp_attempts': 1},
              'recovery': {}}
    receipt = {'event': 'group_analysis_input', 'conversation_id': 42, 'window': window,
               'counts': {'fetched_unique': 30, 'included': 30}, 'partial_reasons': [],
               'returned_refs_sha256': hashlib.sha256(json.dumps(refs, separators=(',', ':')).encode()).hexdigest()}
    return manifest, source, result, [receipt]


@pytest.fixture
def golden():
    return golden_case()


def test_real_result_is_independently_recomputable(acceptance, golden):
    manifest, source, result, receipts = golden
    report = acceptance.verify_result(result, source, manifest, 'complete', receipts=receipts)
    assert report['ok'] and report['checks'] and all(report['checks'].values())


@pytest.mark.parametrize('receipt_mode', ['file', 'directory', 'unreadable'])
def test_case_seals_only_the_current_raw_receipts(acceptance, golden, tmp_path, monkeypatch, receipt_mode):
    from io import BytesIO

    manifest, source, result, receipts = golden
    manifest_path = tmp_path/'manifest.json'
    manifest_path.write_text(json.dumps(manifest), encoding='utf8')
    config = tmp_path/'native.json'
    config.write_text('{}', encoding='utf8')
    wheel = tmp_path/'flowagent.whl'
    with ZipFile(wheel, 'w') as archive:
        archive.writestr('flowagent/__init__.py', '')
    log_dir = tmp_path/'logs'
    log_dir.mkdir()
    log = log_dir/('mcp.log' if receipt_mode == 'directory' else 'case.jsonl')
    receipt_line = json.dumps(receipts[0], ensure_ascii=False).encode('utf8') + b'\n'
    log.write_bytes(receipt_line)  # 上一轮的同一条回执不能混进本轮证据。
    raw = b'INFO current invocation\r\n' + receipt_line

    class Response(BytesIO):
        status = 200

    def receive(_request, *, timeout):
        with log.open('ab') as handle:
            handle.write(raw)
        return Response(json.dumps(result).encode('utf8'))

    monkeypatch.setattr(acceptance, 'urlopen', receive)
    monkeypatch.setattr(acceptance, 'collect_source', lambda *_: source)
    monkeypatch.setattr(acceptance, 'fetch_json', lambda _url: {'package_fingerprint': acceptance.wheel_fingerprint(wheel)})
    if receipt_mode == 'unreadable':
        read_bytes = Path.read_bytes

        def deny_log(path):
            if path == log:
                raise PermissionError('receipt file cannot be read')
            return read_bytes(path)

        monkeypatch.setattr(Path, 'read_bytes', deny_log)
    output = tmp_path/'run/http-1'
    report = acceptance.run_case(config=config, manifest_path=manifest_path, wheel=wheel, output=output,
                                 entry='http', expectation='complete', base_url='http://native.invalid',
                                 receipts_path=log_dir if receipt_mode == 'directory' else log,
                                 env={'IM_BASE_URL': 'http://im.invalid', 'IM_TOOLS_MCP_TOKEN': 'test-token'})

    if receipt_mode == 'unreadable':
        assert report['executed'] and not report['ok']
        assert report['receipt_log_errors'] == {'case.jsonl': 'PermissionError: receipt file cannot be read'}
        assert 'result.json' in report['artifact_sha256']
        return

    assert report['ok']
    snapshot, = output.glob('*.snapshot.log')
    assert snapshot.read_bytes() == raw
    assert report['artifact_sha256'][snapshot.name] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize('failure', ['degraded', 'needs_input', 'partial', 'wrong_count', 'wrong_ratio',
                                   'fake_ref', 'duplicate', 'bad_citation', 'missing_model', 'missing_mcp',
                                   'wrong_digest', 'wrong_window', 'wrong_target', 'source_drift', 'no_receipt', 'empty_reply'])
def test_fake_success_is_rejected(acceptance, golden, failure):
    manifest, source, result, receipts = deepcopy(golden)
    analysis = result['output']['analysis_result']
    if failure in ('degraded', 'needs_input', 'partial'):
        result['status'] = failure
    elif failure == 'wrong_count':
        analysis['statistics']['categories'][0]['count'] = 16
    elif failure == 'wrong_ratio':
        analysis['statistics']['categories'][0]['ratio'] = 75.0
    elif failure == 'fake_ref':
        analysis['assignments'][0]['message_ref'] = 'm999'
    elif failure == 'duplicate':
        analysis['received_refs'][0] = analysis['received_refs'][1]
    elif failure == 'bad_citation':
        analysis['report_refs'] = ['m999']
    elif failure == 'missing_model':
        result['usage']['model_requests'] = 0
    elif failure == 'missing_mcp':
        result['usage']['mcp_attempts'] = 0
    elif failure == 'wrong_digest':
        receipts[0]['returned_refs_sha256'] = 'wrong'
    elif failure == 'wrong_window':
        analysis['effective_window'] = {'start': '2026-11-10T00:00:00+08:00', 'end_exclusive': '2026-11-11T00:00:00+08:00'}
    elif failure == 'wrong_target':
        analysis['conversation_id'] = 43
    elif failure == 'source_drift':
        source[0]['message_ref'] = 'm999'
    elif failure == 'no_receipt':
        receipts = []
    else:
        result['reply'] = ''
    assert not acceptance.verify_result(result, source, manifest, 'complete', receipts=receipts)['ok']


def test_critical_risk_gate_is_stronger_than_overall_accuracy(acceptance, golden):
    manifest, source, result, receipts = deepcopy(golden)
    # 交换一对分类，数量保持 15/15，准确率仍 28/30，但关键风险漏检。
    rows = result['output']['analysis_result']['assignments']
    rows[0]['category'], rows[1]['category'] = rows[1]['category'], rows[0]['category']
    report = acceptance.verify_result(result, source, manifest, 'complete', receipts=receipts)
    assert not report['ok'] and report['checks']['critical_risks'] is False


@pytest.mark.parametrize('failure', ['duplicate', 'too_few', 'missing_critical', 'example', 'naive_time'])
def test_bad_or_placeholder_manifest_is_rejected(acceptance, golden, tmp_path, failure):
    manifest = deepcopy(golden[0])
    if failure == 'duplicate':
        manifest['gold_labels'][0] = manifest['gold_labels'][1]
    elif failure == 'too_few':
        manifest['gold_labels'].pop()
    elif failure == 'missing_critical':
        for label in manifest['gold_labels']:
            label['critical'] = False
    elif failure == 'example':
        manifest['example'] = True
    else:
        manifest['window']['start'] = '2026-11-20T00:00:00'
    path = tmp_path/'manifest.json'
    path.write_text(json.dumps(manifest), encoding='utf8')
    with pytest.raises(ValueError):
        acceptance.load_manifest(path)


def case_values(golden, expectation):
    """手工确定空窗/截断/故障的值，保留与完整场景相同的来源契约。"""
    manifest, source, result, receipts = deepcopy(golden)
    analysis = result['output']['analysis_result']
    if expectation == 'empty':
        source = []
        analysis.update(received_refs=[], assignments=[], failed_refs=[], report_refs=[],
                        requested_window=manifest['empty_window'], effective_window=manifest['empty_window'],
                        window_start=manifest['empty_window']['start'], window_end_exclusive=manifest['empty_window']['end_exclusive'])
        analysis['statistics'] = {'total_messages': 0, 'categories': []}
        analysis['coverage'] = {'received_unique': 0, 'classified': 0, 'failed': 0, 'unprocessed': 0,
                                'unprocessed_detail': [], 'upstream': {'fetched_unique': 0, 'included': 0}}
        result['usage']['model_requests'] = 0
        receipts[0].update(window=manifest['empty_window'], counts={'fetched_unique': 0, 'included': 0})
    elif expectation == 'partial':
        result['status'] = 'partial'
        analysis.update(status='partial', partial_reasons=['message_limit'],
                        received_refs=sorted(f'm{i}' for i in range(1, 11)), assignments=analysis['assignments'][:10])
        analysis['statistics']['total_messages'] = 10
        for category in analysis['statistics']['categories']:
            category['count'] = 5
        analysis['coverage'].update(received_unique=10, classified=10, upstream={'fetched_unique': 30, 'included': 10})
        receipts[0].update(counts={'fetched_unique': 30, 'included': 10}, partial_reasons=['message_limit'])
    elif expectation == 'unavailable':
        result.update(status='degraded', output=None, usage={'model_requests': 1, 'mcp_attempts': 0},
                      recovery={'primary_error': {'code': 'CAPABILITY_UNAVAILABLE'}, 'fallback_attempted': True})
        return manifest, source, result, [{'event': 'group_analysis_error', 'code': 'im_unauthorized'}]
    refs = analysis['received_refs']
    receipts[0]['returned_refs_sha256'] = hashlib.sha256(json.dumps(refs, separators=(',', ':')).encode()).hexdigest()
    return manifest, source, result, receipts


@pytest.mark.parametrize('expectation', ['empty', 'partial'])
def test_honest_empty_and_partial_are_distinct_successful_test_cases(acceptance, golden, expectation):
    manifest, source, result, receipts = case_values(golden, expectation)
    assert acceptance.verify_result(result, source, manifest, expectation, receipts=receipts)['ok']


def test_unavailable_must_fail_for_the_expected_reason(acceptance, golden):
    manifest, source, result, receipts = case_values(golden, 'unavailable')
    assert acceptance.verify_result(result, source, manifest, 'unavailable', receipts=receipts,
                                     expected_cause='im_unauthorized')['ok']
    assert not acceptance.verify_result(result, source, manifest, 'unavailable', receipts=receipts,
                                         expected_cause='mcp_unreachable')['ok']


def write_review_fixture(directory, golden):
    """模拟验收工具已保存的完整九场景证据，专门测试汇总和人审绑定。"""
    def canonical(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    meta = {'run_id': 'acceptance-1', 'wheel_sha256': 'a'*64, 'source_sha256': canonical(golden[1]),
            'manifest_sha256': canonical(golden[0]), 'git_commit': 'commit'}
    (directory/'manifest.json').write_text(json.dumps(golden[0]), encoding='utf8')
    (directory/'run.json').write_text(json.dumps(meta), encoding='utf8')
    cases = {'http-1': ('http', 'complete'), 'http-2': ('http', 'complete'), 'http-3': ('http', 'complete'),
             'cli': ('cli', 'complete'), 'sse': ('sse', 'complete'), 'empty': ('http', 'empty'),
             'partial': ('http', 'partial'), 'im-unauthorized': ('http', 'unavailable'),
             'mcp-unreachable': ('http', 'unavailable')}
    review = {**meta, 'reviewer': 'business-reviewer', 'reviewed_at': '2026-11-29T12:00:00+08:00',
              'verdict': 'pass', 'notes': '核对原文与覆盖率', 'case_report_sha256': {}}
    for case, (entry, expectation) in cases.items():
        folder = directory/case
        folder.mkdir()
        manifest, source, result, receipts = case_values(golden, expectation)
        result['run_id'] = 'native-'+case
        cause = {'im-unauthorized': 'im_unauthorized', 'mcp-unreachable': 'mcp_unreachable'}.get(case)
        if case == 'mcp-unreachable':
            receipts = [{'event': 'mcp_discovery_failed', 'server': 'im', 'cause_type': 'ConnectError'}]
        report = {**meta, 'schema_version': 1, 'case_id': case, 'entry': entry, 'expectation': expectation,
                  'actual_status': result['status'], 'expected_cause': cause, 'source_sha256': canonical(source),
                  'ok': True, 'executed': True, 'skipped': False,
                  'provenance': 'live-business', 'checks': {'verified': True}, 'artifact_sha256': {}}
        artifacts = {'request.json': {}, 'source.json': source, 'result.json': result, 'receipts.jsonl': receipts}
        for name, value in artifacts.items():
            path = folder/name
            path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in value) if name == 'receipts.jsonl'
                            else json.dumps(value, ensure_ascii=False), encoding='utf8')
            report['artifact_sha256'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
        report_file = folder/'report.json'
        report_file.write_text(json.dumps(report), encoding='utf8')
        review['case_report_sha256'][case] = hashlib.sha256(report_file.read_bytes()).hexdigest()
    review_path = directory/'review.json'
    review_path.write_text(json.dumps(review), encoding='utf8')
    return review_path


def test_finalization_requires_all_cases_and_exact_human_review(acceptance, golden, tmp_path):
    review = write_review_fixture(tmp_path, golden)
    assert acceptance.finalize_acceptance(tmp_path, review)['ok']
    data = json.loads(review.read_text(encoding='utf8'))
    data['wheel_sha256'] = 'wrong-wheel'
    review.write_text(json.dumps(data), encoding='utf8')
    assert not acceptance.finalize_acceptance(tmp_path, review)['ok']


@pytest.mark.parametrize('failure', ['zero_cases', 'skipped', 'old_review', 'edited_evidence', 'missing_review'])
def test_finalizer_rejects_vacuous_or_changed_evidence(acceptance, golden, tmp_path, failure):
    review = write_review_fixture(tmp_path, golden)
    if failure == 'zero_cases':
        for path in tmp_path.glob('*/report.json'):
            path.unlink()
    elif failure == 'skipped':
        path = tmp_path/'cli/report.json'
        data = json.loads(path.read_text(encoding='utf8'))
        data['skipped'] = True
        path.write_text(json.dumps(data), encoding='utf8')
    elif failure == 'old_review':
        path = tmp_path/'cli/report.json'
        data = json.loads(path.read_text(encoding='utf8'))
        data['native_run_id'] = 'a-new-execution'
        path.write_text(json.dumps(data), encoding='utf8')
    elif failure == 'edited_evidence':
        (tmp_path/'cli/result.json').write_text('{}', encoding='utf8')
    else:
        review.unlink()
    assert not acceptance.finalize_acceptance(tmp_path, review)['ok']


def test_missing_live_configuration_fails_instead_of_skipping(acceptance, tmp_path):
    result = subprocess.run([sys.executable, str(Path(acceptance.__file__)), '--config', 'missing.json',
                             '--manifest', 'missing.json', '--entry', 'http', '--output', str(tmp_path/'case')],
                            capture_output=True, text=True, encoding='utf8', check=False,
                            env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'})
    assert result.returncode == 2


def test_known_protocol_simulator_is_not_accepted_as_live_source(acceptance, golden, monkeypatch):
    monkeypatch.setattr(acceptance, 'fetch_json', lambda *args: {'ok': True, 'provenance': 'protocol-simulator'})
    with pytest.raises(ValueError, match='simulator'):
        acceptance.collect_source(golden[0], 'http://simulator.invalid', 'token')


def test_independent_source_reader_paginates_unsorted_times_and_deduplicates(acceptance, golden, monkeypatch):
    requests = []
    pages = [
        {'items': [{'id': 20, 'created_at': '2026-11-01T00:00:00Z', 'content': '旧消息'},
                   {'id': 21, 'created_at': '2026-11-20T02:00:00Z', 'content': '报警'}], 'has_more': True},
        {'items': [{'id': 2, 'created_at': '2026-11-20T02:00:00Z', 'content': '建议'},
                   {'id': 21, 'created_at': '2026-11-20T02:00:00Z', 'content': '报警'}], 'has_more': False}]

    def fetch(url, token):
        assert token == 'source-token'
        requests.append(url)
        return {'ok': True} if url.endswith('/health') else pages.pop(0)

    monkeypatch.setattr(acceptance, 'fetch_json', fetch)
    result = acceptance.collect_source(golden[0], 'http://actual-im.invalid', 'source-token')
    assert [row['message_ref'] for row in result] == ['m2', 'm21']
    assert requests[-1].endswith('&before_id=20')


def test_health_identifies_actual_package_bytes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import flowagent
    from tests.native_helpers import FakeModel
    from tests.test_native_http import make_app

    app, _, _ = make_app(tmp_path, monkeypatch, lambda: FakeModel(default_text='ok'))
    value = TestClient(app).get('/health').json()
    root = Path(flowagent.__file__).parent
    modules = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*.py')}
    expected = hashlib.sha256(json.dumps(modules, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert value.get('package_fingerprint') == expected
    assert value.get('package_version') == flowagent.__version__


def test_manifest_gate_is_not_removed_by_python_optimization(acceptance, golden, tmp_path):
    manifest = deepcopy(golden[0])
    for label in manifest['gold_labels']:
        label['critical'] = False
    path = tmp_path/'no-critical.json'
    path.write_text(json.dumps(manifest), encoding='utf8')
    verifier = importlib.import_module('scripts.group_analysis_verifier')
    namespace = {'__name__': 'optimized_verifier'}
    source = Path(verifier.__file__).read_text(encoding='utf8')
    exec(compile(source, verifier.__file__, 'exec', optimize=2), namespace)
    with pytest.raises(ValueError):
        namespace['load_manifest'](path)
