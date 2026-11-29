"""真实群分析验收 CLI：读取实际 IM，调用已安装制品，保存逐项证据。"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import zipfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.group_analysis_verifier import (  # noqa: E402
    digest, file_digest, finalize_acceptance, load_manifest, timestamp, verify_result, write_json,
)

__all__ = ['load_manifest', 'collect_source', 'verify_result', 'finalize_acceptance', 'run_case']


def fetch_json(url: str, token: str | None = None):
    request = Request(url, headers={'Authorization': 'Bearer '+token} if token else {})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def collect_source(manifest: dict, im_base_url: str, token: str) -> list[dict]:
    """独立按 IM REST 翻页；不复用业务服务的过滤/统计函数。"""
    base = im_base_url.rstrip('/')
    try:
        health = fetch_json(base+'/health', token)
        if isinstance(health, dict) and health.get('provenance') == 'protocol-simulator':
            raise ValueError('protocol simulator cannot provide live-business evidence')
    except HTTPError as error:
        if error.code >= 500:
            raise
    window = manifest['window']
    start, end = timestamp(window['start']), timestamp(window['end_exclusive'])
    before, rows = None, {}
    for _ in range(100):
        query = '?page_size=100' + (f'&before_id={before}' if before is not None else '')
        page = fetch_json(f"{base}/conversations/{manifest['conversation_id']}/messages"+query, token)
        items = page.get('items')
        if not isinstance(items, list) or type(page.get('has_more')) is not bool:
            raise ValueError('IM returned malformed page')
        for row in items:
            if not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] < 1:
                raise ValueError('IM returned invalid message id')
            created = timestamp(row['created_at'])
            if start <= created < end and not row.get('is_deleted'):
                if row.get('message_type', 'text') != 'text':
                    raise ValueError('live manifest window must contain text messages only')
                text = row.get('content')
                if isinstance(text, str) and text.strip():
                    rows[row['id']] = {'id': row['id'], 'message_ref': 'm'+str(row['id']),
                                      'timestamp': created.isoformat(), 'text': ' '.join(text.split())}
        if not page['has_more']:
            return sorted(rows.values(), key=lambda row: (timestamp(row['timestamp']), row['id']))
        if not items or (before is not None and items[0]['id'] >= before):
            raise ValueError('IM pagination did not advance')
        before = items[0]['id']
    raise ValueError('cannot prove complete IM source within 100 pages')


def read_receipts(path: Path) -> list[dict]:
    receipts = []
    files = sorted(path.glob('*.log')) if path.is_dir() else [path]
    for file in files:
        for line in file.read_text(encoding='utf8', errors='replace').splitlines():
            try:
                row = json.loads(line[line.index('{'):])
                if row.get('event') in ('group_analysis_input', 'group_analysis_error', 'mcp_discovery_failed'):
                    receipts.append({'component': 'workflow' if row['event'] == 'mcp_discovery_failed' else 'im-tools-mcp', **row})
            except (ValueError, TypeError, AttributeError):
                continue
    return receipts


def wheel_fingerprint(wheel: Path) -> str:
    """由 wheel 的实际代码计算指纹，不能仅用同名版本冒充同一制品。"""
    with zipfile.ZipFile(wheel) as archive:
        modules = {name[len('flowagent/'):]: hashlib.sha256(archive.read(name)).hexdigest()
                   for name in archive.namelist() if name.startswith('flowagent/') and name.endswith('.py')}
    return hashlib.sha256(json.dumps(modules, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def run_case(*, config: Path, manifest_path: Path, wheel: Path, output: Path, entry: str,
             expectation: str, receipts_path: Path, base_url: str = '', expected_cause: str | None = None,
             executable: str | None = None, case_id: str | None = None, env: dict | None = None) -> dict:
    """一 case 一次业务执行；源数据前后各读取，变化即拒绝采纳。"""
    env = dict(os.environ if env is None else env)
    env.pop('PYTHONPATH', None)
    env.update(PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    manifest = load_manifest(manifest_path)
    if not config.is_file() or not wheel.is_file():
        raise ValueError('config and actual wheel files are required')
    required = ['IM_BASE_URL', 'IM_TOOLS_MCP_TOKEN']
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise ValueError('missing live configuration: '+', '.join(missing))
    if expectation == 'unavailable' and expected_cause not in ('im_unauthorized', 'mcp_unreachable'):
        raise ValueError('unavailable expectation requires an explicit cause')
    golden = collect_source(manifest, env['IM_BASE_URL'], env['IM_TOOLS_MCP_TOKEN'])
    if {row['message_ref'] for row in golden} != {row['message_ref'] for row in manifest['gold_labels']}:
        raise ValueError('source_drift: IM window does not match 30 annotated refs')
    effective = {**manifest, 'window': manifest['empty_window']} if expectation == 'empty' else manifest
    source = collect_source(effective, env['IM_BASE_URL'], env['IM_TOOLS_MCP_TOKEN']) if expectation == 'empty' else golden
    if expectation == 'empty' and source:
        raise ValueError('empty window actually contains messages')
    output.mkdir(parents=True, exist_ok=True)
    metadata_path = output.parent/'run.json'
    metadata = {'run_id': uuid.uuid4().hex, 'wheel_sha256': file_digest(wheel), 'source_sha256': digest(golden),
                'git_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=Path(__file__).resolve().parents[1], text=True).strip()}
    if metadata_path.exists():
        previous = json.loads(metadata_path.read_text(encoding='utf8'))
        if any(previous.get(k) != metadata[k] for k in ('wheel_sha256', 'source_sha256', 'git_commit')):
            raise ValueError('source/artifact drift within acceptance run')
        metadata = previous
    else:
        write_json(metadata_path, metadata)
    case_id = case_id or output.name
    local = ZoneInfo('Asia/Shanghai')
    window = effective['window']
    start = timestamp(window['start']).astimezone(local).strftime('%Y年%m月%d日%H:%M')
    end = timestamp(window['end_exclusive']).astimezone(local).strftime('%Y年%m月%d日%H:%M')
    request = {'workflow': 'group_analysis', 'correlation_id': metadata['run_id']+'-'+case_id,
               'inputs': {'message': f"分析本群{start}至{end}，按{'、'.join(manifest['taxonomy'])}统计",
                          'analysis_target': {'conversation_id': manifest['conversation_id']}}}
    write_json(output/'request.json', request)
    write_json(output/'source.json', source)
    started = datetime.now(timezone.utc).isoformat()
    report = {**metadata, 'schema_version': 1, 'case_id': case_id, 'entry': entry, 'expectation': expectation,
              'source_sha256': digest(source), 'started_at': started, 'executed': True, 'skipped': False,
              'provenance': 'live-business', 'ok': False, 'checks': {}}
    try:
        expected_fingerprint = wheel_fingerprint(wheel)
        if entry == 'cli':
            executable = executable or str(Path(sys.executable).with_name('flowagent.exe' if os.name == 'nt' else 'flowagent'))
            if not Path(executable).is_file():
                executable = shutil.which('flowagent')
            if not executable:
                raise ValueError('installed flowagent console script is missing')
            interpreter = Path(executable).with_name('python.exe' if os.name == 'nt' else 'python')
            probe = subprocess.run([str(interpreter), '-c',
                'from flowagent.adapters.http import package_fingerprint; print(package_fingerprint())'],
                cwd=output, env=env, capture_output=True, text=True, encoding='utf8', timeout=30, check=False)
            runtime_fingerprint = probe.stdout.strip() if probe.returncode == 0 else ''
        else:
            runtime_fingerprint = fetch_json(base_url.rstrip('/')+'/health').get('package_fingerprint')
        if runtime_fingerprint != expected_fingerprint:
            raise ValueError('running package does not match supplied wheel fingerprint')
        if entry == 'cli':
            executable = executable or str(Path(sys.executable).with_name('flowagent.exe' if os.name == 'nt' else 'flowagent'))
            if not Path(executable).is_file():
                executable = shutil.which('flowagent')
            if not executable:
                raise ValueError('installed flowagent console script is missing')
            completed = subprocess.run([executable, 'run', '--config', str(config), '--input-file', str(output/'request.json')],
                                       env=env, cwd=output, capture_output=True, text=True, encoding='utf8', timeout=120, check=False)
            (output/'cli.stderr.log').write_text(completed.stderr, encoding='utf8')
            if not completed.stdout.strip():
                raise RuntimeError('flowagent returned no JSON: '+completed.stderr[-2000:])
            result = json.loads(completed.stdout)
            transport_ok = completed.returncode == {'completed': 0, 'partial': 0, 'needs_input': 0, 'degraded': 2, 'failed': 1, 'cancelled': 130}.get(result.get('status'))
        else:
            path = '/runs/stream' if entry == 'sse' else '/runs'
            req = Request(base_url.rstrip('/')+path, data=json.dumps(request, ensure_ascii=False).encode('utf8'),
                          headers={'Content-Type': 'application/json'})
            with urlopen(req, timeout=120) as response:
                text = response.read().decode('utf8')
                transport_ok = response.status == 200
            if entry == 'sse':
                events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith('data: ')]
                terminal = [event for event in events if event['kind'] == 'run.finished']
                result = terminal[0]['data']['result'] if terminal else {}
                transport_ok = transport_ok and len(terminal) == 1 and events[-1]['kind'] == 'run.finished'
                transport_ok = transport_ok and [event['seq'] for event in events] == list(range(len(events)))
                transport_ok = transport_ok and events[0]['kind'] == 'run.started' and len({event['run_id'] for event in events}) == 1
                transport_ok = transport_ok and result.get('run_id') == events[-1]['run_id']
                (output/'events.jsonl').write_text('\n'.join(json.dumps(e, ensure_ascii=False) for e in events)+'\n', encoding='utf8')
            else:
                result = json.loads(text)
        write_json(output/'result.json', result)
        receipts = read_receipts(receipts_path)
        (output/'receipts.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in receipts)+'\n', encoding='utf8')
        source_after = collect_source(effective, env['IM_BASE_URL'], env['IM_TOOLS_MCP_TOKEN'])
        write_json(output/'source_after.json', source_after)
        verdict = verify_result(result, source, manifest, expectation, receipts=receipts, expected_cause=expected_cause)
        report.update(verdict)
        report['checks'].update(transport=transport_ok, source_stable=digest(source) == digest(source_after),
                                artifact_fingerprint=runtime_fingerprint == expected_fingerprint)
        report['ok'] = all(report['checks'].values())
        report['native_run_id'] = result.get('run_id')
        report['usage'] = result.get('usage')
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        report['checks']['execution'] = False
        print(report['error'], file=sys.stderr)
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    # 服务退出还会写日志；封存快照后再绑定哈希，避免关闭日志使已核对证据失效。
    raw_logs = list(receipts_path.glob('*.log')) if receipts_path.is_dir() else []
    for raw in raw_logs:
        if not raw.name.endswith('.snapshot.log'):
            (output/(raw.stem+'.snapshot.log')).write_bytes(raw.read_bytes())
    report['artifact_sha256'] = {p.name: file_digest(p) for p in output.iterdir() if p.is_file()
                                and p.name != 'report.json' and (p.suffix in ('.json', '.jsonl') or p.name.endswith('.snapshot.log'))}
    report['artifact_paths'] = [p.name for p in output.iterdir() if p.is_file()]
    write_json(output/'report.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--finalize', type=Path)
    parser.add_argument('--review', type=Path)
    for name in ('config', 'manifest', 'wheel', 'receipts', 'output'):
        parser.add_argument('--'+name, type=Path)
    parser.add_argument('--entry', choices=['cli', 'http', 'sse'], default='http')
    parser.add_argument('--expect', choices=['complete', 'empty', 'partial', 'unavailable'], default='complete')
    parser.add_argument('--cause', choices=['im_unauthorized', 'mcp_unreachable'])
    parser.add_argument('--base-url', default='')
    parser.add_argument('--flowagent')
    args = parser.parse_args(argv)
    try:
        if args.finalize:
            report = finalize_acceptance(args.finalize, args.review or args.finalize/'review.json')
        else:
            if any(getattr(args, key) is None for key in ('config', 'manifest', 'wheel', 'receipts', 'output')):
                raise ValueError('--config, --manifest, --wheel, --receipts and --output are required')
            report = run_case(config=args.config.resolve(), manifest_path=args.manifest.resolve(), wheel=args.wheel.resolve(),
                              receipts_path=args.receipts.resolve(), output=args.output.resolve(), entry=args.entry,
                              expectation=args.expect, base_url=args.base_url, expected_cause=args.cause, executable=args.flowagent)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report['ok'] else 1
    except (ValueError, OSError) as error:
        print(f'[验收配置错误] {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
