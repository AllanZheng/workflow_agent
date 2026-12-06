"""群分析验收判定：独立复算，不导入工作流或服务端的生成算法。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import hashlib
import json
from pathlib import Path

CASES = {'http-1': ('http', 'complete'), 'http-2': ('http', 'complete'), 'http-3': ('http', 'complete'),
         'cli': ('cli', 'complete'), 'sse': ('sse', 'complete'), 'empty': ('http', 'empty'),
         'partial': ('http', 'partial'), 'im-unauthorized': ('http', 'unavailable'),
         'mcp-unreachable': ('http', 'unavailable')}

CASE_CAUSES = {'im-unauthorized': 'im_unauthorized', 'mcp-unreachable': 'mcp_unreachable'}


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('time must contain timezone')
    return parsed


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf8')).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf8')


def load_manifest(path: Path) -> dict:
    """人工标注是独立判据，示例或不完整标注不能自动变成真实验收。"""
    value = json.loads(path.read_text(encoding='utf8'))
    try:
        valid = (value['schema_version'] == 1 and not value.get('example')
                 and type(value['conversation_id']) is int and value['conversation_id'] > 0
                 and value['taxonomy'] == ['风险类', '建议类'])
        labels = value['gold_labels']
        valid = valid and len(labels) == 30 and len({row['message_ref'] for row in labels}) == 30
        valid = valid and all(isinstance(row['message_ref'], str) and row['message_ref'] and row['category'] in value['taxonomy'] for row in labels)
        valid = valid and sum(row.get('critical') is True and row['category'] == '风险类' for row in labels) >= 3
        for window in (value['window'], value['empty_window']):
            start, end = timestamp(window['start']), timestamp(window['end_exclusive'])
            valid = valid and 0 < (end-start).total_seconds() <= 31*86400
            valid = valid and not any((start.second, start.microsecond, end.second, end.microsecond))
        # 验收门禁不能依赖 assert；优化解释器也必须执行约束。
        if not valid:
            raise ValueError('manifest constraints failed')
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('invalid manifest: require actual 30 unique labels, 3 critical risks and timezone-aware minute windows') from error
    return value


def same_window(actual, expected) -> bool:
    try:
        return all(timestamp(actual[key]) == timestamp(expected[key]) for key in ('start', 'end_exclusive'))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def verify_result(result: dict, source: list[dict], manifest: dict, expectation: str, *,
                  receipts: list[dict], expected_cause: str | None = None) -> dict:
    """校验来源、分类集合、数量和终态；失败返回逐项检查，不依赖退出码。"""
    checks: dict[str, bool] = {}

    def check(name, condition):
        checks[name] = bool(condition)

    try:
        check('reply', isinstance(result.get('reply'), str) and (expectation == 'unavailable' or bool(result['reply'].strip())))
        if expectation == 'unavailable':
            check('failure_status', result.get('status') in ('failed', 'degraded'))
            primary = result.get('recovery', {}).get('primary_error') or result.get('error') or {}
            check('primary_error', primary.get('code') == 'CAPABILITY_UNAVAILABLE')
            check('no_fake_analysis', not (result.get('output') or {}).get('analysis_result'))
            check('single_fallback', result.get('usage', {}).get('model_requests', 99) <= 1)
            if expected_cause == 'im_unauthorized':
                matched = any(r.get('event') == 'group_analysis_error' and r.get('code') == 'im_unauthorized' for r in receipts)
            elif expected_cause == 'mcp_unreachable':
                matched = any(r.get('event') == 'mcp_discovery_failed' and r.get('server') == 'im'
                              and r.get('cause_type') in ('ConnectError', 'ConnectionError', 'ConnectionRefusedError') for r in receipts)
            else:
                matched = False
            check('expected_failure_cause', matched)
        else:
            check('expected_status', result.get('status') == ('partial' if expectation == 'partial' else 'completed'))
            analysis = result['output']['analysis_result']
            check('analysis_status', analysis['status'] == ('partial' if expectation == 'partial' else 'complete'))
            window = manifest['empty_window'] if expectation == 'empty' else manifest['window']
            check('target', analysis['conversation_id'] == manifest['conversation_id'])
            check('requested_window', same_window(analysis['requested_window'], window))
            check('effective_window', same_window(analysis['effective_window'], window))
            source_refs = [row['message_ref'] for row in source]
            check('unique_source', len(source_refs) == len(set(source_refs)))
            check('source_times', all(timestamp(window['start']) <= timestamp(row['timestamp']) < timestamp(window['end_exclusive']) for row in source))
            labels = {row['message_ref']: row for row in manifest['gold_labels']}
            check('source_manifest', not source if expectation == 'empty' else set(source_refs) == set(labels))
            ordered = sorted(source, key=lambda row: (timestamp(row['timestamp']), row['id']))
            expected_refs = {row['message_ref'] for row in (ordered[:10] if expectation == 'partial' else ordered)}
            received = analysis['received_refs']
            assignments = analysis['assignments']
            assigned = [row['message_ref'] for row in assignments]
            failed = analysis['failed_refs']
            unprocessed = [row['message_ref'] for row in analysis['coverage'].get('unprocessed_detail', [])]
            check('received_refs', set(received) == expected_refs and len(received) == len(expected_refs))
            groups = [set(assigned), set(failed), set(unprocessed)]
            check('partition', len(assigned) == len(groups[0]) and len(failed) == len(groups[1])
                  and len(unprocessed) == len(groups[2]) and not any(groups[i] & groups[j] for i, j in ((0, 1), (0, 2), (1, 2)))
                  and set().union(*groups) == set(received))
            coverage = analysis['coverage']
            check('coverage', [coverage[k] for k in ('received_unique', 'classified', 'failed', 'unprocessed')]
                  == [len(received), len(assigned), len(failed), len(unprocessed)])
            check('upstream_counts', coverage['upstream']['fetched_unique'] == len(source)
                  and coverage['upstream']['included'] == len(received))
            counter = Counter(row['category'] for row in assignments)
            check('categories', set(counter) <= set(manifest['taxonomy']) | {'未归类'})
            statistics = analysis['statistics']
            rows = statistics['categories']
            check('statistics', statistics['total_messages'] == len(assigned) and len(rows) == len(counter)
                  and len({row['name'] for row in rows}) == len(rows)
                  and {row['name']: row['count'] for row in rows} == dict(counter))
            check('ratios', all(row['ratio'] == round(row['count'] * 100 / len(assigned), 1) for row in rows) if assigned else not rows)
            report_refs = analysis.get('report_refs', [])
            check('report_refs', len(report_refs) == len(set(report_refs)) and set(report_refs) <= set(assigned))
            check('mcp_called', result['usage']['mcp_attempts'] >= 1)
            check('model_called', result['usage']['model_requests'] == 0 if expectation == 'empty' else result['usage']['model_requests'] >= 1)
            if expectation == 'complete':
                correct = sum(row['category'] == labels.get(row['message_ref'], {}).get('category') for row in assignments)
                check('classification_accuracy', correct >= 27 and len(assigned) == 30 and not failed and not unprocessed)
                by_ref = {row['message_ref']: row['category'] for row in assignments}
                check('critical_risks', all(by_ref.get(ref) == label['category'] for ref, label in labels.items() if label.get('critical')))
            check('partial_reason', 'message_limit' in analysis['partial_reasons'] if expectation == 'partial' else not analysis['partial_reasons'])
            ref_hash = hashlib.sha256(json.dumps(sorted(set(received)), ensure_ascii=False, separators=(',', ':')).encode('utf8')).hexdigest()
            matched = [r for r in receipts if r.get('event') == 'group_analysis_input'
                       and r.get('conversation_id') == manifest['conversation_id'] and same_window(r.get('window'), window)
                       and r.get('returned_refs_sha256') == ref_hash and r.get('counts') == coverage['upstream']
                       and set(r.get('partial_reasons', [])) <= set(analysis['partial_reasons'])]
            check('fetch_receipt', len(matched) == 1)
    except (KeyError, ValueError, TypeError, AttributeError, ZeroDivisionError):
        check('result_schema', False)
    return {'ok': bool(checks) and all(checks.values()), 'checks': checks,
            'expected_status': expectation, 'actual_status': result.get('status')}


def finalize_acceptance(run_dir: Path, review_path: Path) -> dict:
    """按冻结标注复算封存证据；缺失、无效和明确拒绝的人审分别处理。"""
    checks, review_state = {}, 'missing'
    try:
        metadata = json.loads((run_dir/'run.json').read_text(encoding='utf8'))
        manifest = load_manifest(run_dir/'manifest.json')
        checks['frozen_manifest'] = metadata.get('manifest_sha256') == digest(manifest)
        hashes, native_ids = {}, []
        for case, (entry, expectation) in CASES.items():
            folder, report_path = run_dir/case, run_dir/case/'report.json'
            try:
                report = json.loads(report_path.read_text(encoding='utf8'))
                hashes[case] = file_digest(report_path)
                valid = report.get('ok') is True and report.get('executed') is True and not report.get('skipped')
                valid = valid and bool(report.get('checks')) and all(value is True for value in report['checks'].values())
                valid = valid and (report['entry'], report['expectation'], report['case_id']) == (entry, expectation, case)
                valid = valid and report.get('expected_cause') == CASE_CAUSES.get(case)
                valid = valid and report.get('provenance') == 'live-business'
                valid = valid and all(report.get(k) == metadata.get(k) for k in ('run_id', 'wheel_sha256', 'git_commit', 'manifest_sha256'))
                valid = valid and all(name in report['artifact_sha256'] for name in ('request.json', 'source.json', 'result.json', 'receipts.jsonl'))
                for name, expected in report['artifact_sha256'].items():
                    path = folder/name
                    valid = valid and path.resolve().is_relative_to(folder.resolve()) and file_digest(path) == expected
                native = json.loads((folder/'result.json').read_text(encoding='utf8'))
                source = json.loads((folder/'source.json').read_text(encoding='utf8'))
                receipts = [json.loads(line) for line in (folder/'receipts.jsonl').read_text(encoding='utf8').splitlines() if line.strip()]
                # 不能只信 report 中的绿色布尔值；重新核对原始结果、来源和该场景的特定故障。
                valid = valid and report.get('source_sha256') == digest(source)
                valid = valid and (not source if expectation == 'empty' else digest(source) == metadata.get('source_sha256'))
                verdict = verify_result(native, source, manifest, expectation, receipts=receipts, expected_cause=CASE_CAUSES.get(case))
                valid = valid and verdict['ok']
                native_ids.append(native['run_id'])
                checks[case] = bool(valid)
            except (OSError, KeyError, TypeError, ValueError, AttributeError):
                checks[case] = False
        checks['independent_executions'] = len(native_ids) == len(CASES) and len(set(native_ids)) == len(CASES)
        template = {**metadata, 'case_report_sha256': hashes, 'reviewer': '', 'reviewed_at': '', 'verdict': '', 'notes': ''}
        write_json(run_dir/'review-template.json', template)
        try:
            review = json.loads(review_path.read_text(encoding='utf8'))
            bound = (review.get('verdict') in ('pass', 'fail') and bool(review.get('reviewer', '').strip())
                     and bool(review.get('notes', '').strip()) and bool(timestamp(review['reviewed_at']))
                     and review.get('case_report_sha256') == hashes
                     and all(review.get(k) == metadata.get(k) for k in ('run_id', 'wheel_sha256', 'source_sha256', 'manifest_sha256', 'git_commit')))
            review_state = ('approved' if review['verdict'] == 'pass' else 'rejected') if bound else 'invalid'
            checks['manual_review'] = review_state == 'approved'
        except FileNotFoundError:
            checks['manual_review'] = False
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            review_state = 'invalid'
            checks['manual_review'] = False
    except (OSError, ValueError, TypeError, AttributeError):
        checks['run_metadata'] = False
    summary = {'ok': bool(checks) and all(checks.values()), 'checks': checks, 'review_state': review_state}
    summary['status'] = ('accepted' if summary['ok'] else 'pending_manual'
                         if review_state == 'missing' and all(v for k, v in checks.items() if k != 'manual_review') else 'failed')
    run_dir.mkdir(parents=True, exist_ok=True)
    write_json(run_dir/'summary.json', summary)
    return summary
