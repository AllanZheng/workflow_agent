"""整分支审阅反例：故障身份、重跑、冻结标注、分页和人工结论。"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.group_analysis_acceptance as driver
import scripts.smoke_native_container as container_smoke
from tests.test_group_analysis_acceptance import golden_case, write_review_fixture, case_values


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf8')


@pytest.mark.parametrize('field', ['declared_cause', 'receipt_cause'])
def test_same_fault_cannot_satisfy_two_negative_cases(tmp_path, field):
    review_path = write_review_fixture(tmp_path, golden_case())
    report_path = tmp_path/'mcp-unreachable/report.json'
    report = json.loads(report_path.read_text(encoding='utf8'))
    if field == 'declared_cause':
        report['expected_cause'] = 'im_unauthorized'
    else:
        receipt_path = tmp_path/'mcp-unreachable/receipts.jsonl'
        save_json(receipt_path, {'event': 'group_analysis_error', 'code': 'im_unauthorized'})
        report['artifact_sha256']['receipts.jsonl'] = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    save_json(report_path, report)
    review = json.loads(review_path.read_text(encoding='utf8'))
    review['case_report_sha256']['mcp-unreachable'] = hashlib.sha256(report_path.read_bytes()).hexdigest()
    save_json(review_path, review)
    assert not driver.finalize_acceptance(tmp_path, review_path)['ok']


def test_snapshot_logs_cannot_be_reused_as_fresh_receipts(tmp_path):
    record = {'event': 'group_analysis_error', 'code': 'im_unauthorized'}
    save_json(tmp_path/'mcp.log', record)
    save_json(tmp_path/'mcp.snapshot.log', record)
    assert len(driver.read_receipts(tmp_path)) == 1


def test_receipts_are_read_only_after_current_attempt_offset(tmp_path):
    path = tmp_path/'mcp.log'
    old = {'event': 'group_analysis_error', 'code': 'im_unauthorized'}
    path.write_text(json.dumps(old)+'\n', encoding='utf8')
    offset = path.stat().st_size
    new = {'event': 'mcp_discovery_failed', 'server': 'im', 'cause_type': 'ConnectError'}
    with path.open('a', encoding='utf8') as stream:
        stream.write(json.dumps(new)+'\n')
    rows = driver.read_receipts(tmp_path, offsets={path: offset})
    assert len(rows) == 1 and rows[0]['event'] == 'mcp_discovery_failed'


def test_failed_source_preflight_invalidates_previous_pass(tmp_path, monkeypatch):
    manifest, _, _, _ = golden_case()
    config, wheel, manifest_path = tmp_path/'native.json', tmp_path/'artifact.whl', tmp_path/'candidate.json'
    config.write_text('{}', encoding='utf8')
    wheel.write_bytes(b'fake-archive-never-reached')
    save_json(manifest_path, manifest)
    output = tmp_path/'http-1'
    output.mkdir()
    save_json(output/'report.json', {'ok': True, 'executed': True})

    def unavailable(*args):
        raise OSError('source is offline')

    monkeypatch.setattr(driver, 'collect_source', unavailable)
    try:
        driver.run_case(config=config, manifest_path=manifest_path, wheel=wheel, output=output,
                        entry='http', expectation='complete', receipts_path=tmp_path,
                        env={'IM_BASE_URL': 'http://im.invalid', 'IM_TOOLS_MCP_TOKEN': 'token'})
    except OSError:
        pass
    report = json.loads((output/'report.json').read_text(encoding='utf8'))
    assert report['ok'] is False
    assert report['failure_kind'] == 'external'


def test_frozen_manifest_changes_cannot_be_finalized(tmp_path):
    review = write_review_fixture(tmp_path, golden_case())
    manifest_path = tmp_path/'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf8'))
    manifest['gold_labels'][6]['category'] = '建议类'
    save_json(manifest_path, manifest)
    assert not driver.finalize_acceptance(tmp_path, review)['ok']


def test_new_case_cannot_change_labels_under_existing_run_id(tmp_path, monkeypatch):
    golden = golden_case()
    write_review_fixture(tmp_path, golden)
    candidate = deepcopy(golden[0])
    candidate['gold_labels'][6]['category'] = '建议类'
    path = tmp_path/'candidate.json'
    save_json(path, candidate)
    config, wheel = tmp_path/'native.json', tmp_path/'artifact.whl'
    config.write_text('{}', encoding='utf8')
    wheel.write_bytes(b'not-used')
    calls = []

    def collect(*args):
        calls.append(True)
        return golden[1]

    monkeypatch.setattr(driver, 'collect_source', collect)
    try:
        driver.run_case(config=config, manifest_path=path, wheel=wheel, output=tmp_path/'http-2',
                        entry='http', expectation='complete', receipts_path=tmp_path,
                        env={'IM_BASE_URL': 'http://im.invalid', 'IM_TOOLS_MCP_TOKEN': 'token'})
    except ValueError:
        pass
    report = json.loads((tmp_path/'http-2/report.json').read_text(encoding='utf8'))
    assert not report['ok'] and 'manifest' in report['error'].lower()
    assert not calls, 'frozen labels must be checked before external source calls'


def test_explicit_manual_rejection_is_failed_not_pending(tmp_path):
    path = write_review_fixture(tmp_path, golden_case())
    review = json.loads(path.read_text(encoding='utf8'))
    review['verdict'] = 'fail'
    save_json(path, review)
    result = driver.finalize_acceptance(tmp_path, path)
    assert result['status'] == 'failed' and result['review_state'] == 'rejected'


def test_failed_negative_case_can_have_empty_reply():
    manifest, source, result, receipts = case_values(golden_case(), 'unavailable')
    result.update(status='failed', reply='')
    assert driver.verify_result(result, source, manifest, 'unavailable', receipts=receipts,
                                expected_cause='im_unauthorized')['ok']


def test_optimized_container_smoke_still_rejects_failed_business(tmp_path, monkeypatch):
    source_path = Path(container_smoke.__file__)
    namespace = {'__name__': 'optimized_container', '__file__': str(source_path)}
    exec(compile(source_path.read_text(encoding='utf8'), str(source_path), 'exec', optimize=2), namespace)
    paths = []

    def fake_run(command, **kwargs):
        if 'exec' in command:
            path = command[-2]
            paths.append(path)
            value = {'ok': True} if path == '/health' else {'status': 'failed'}
            stdout = json.dumps(value) if path != '/runs/stream' else ''
        else:
            stdout = 'group_analysis_input' if 'logs' in command else ''
        return SimpleNamespace(returncode=0, stdout=stdout, stderr='')

    monkeypatch.setattr(namespace['subprocess'], 'run', fake_run)
    result = namespace['run_smoke'](tmp_path/'compose.yml', tmp_path/'native.json', tmp_path/'output')
    assert result['ok'] is False
    assert '/health' in paths
