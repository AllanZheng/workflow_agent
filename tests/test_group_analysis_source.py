"""IM-01～08：实际 IM 客户端消费受控 REST，分页边界不能伪装完整。"""
import hashlib
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

import flowagent.app as assembly
from flowagent.clients.mcp import McpServerConfig
from services.im_tools_mcp import app as service_app
from services.im_tools_mcp.config import Settings, SettingsError
from services.im_tools_mcp.im_client import ImClient, ImError
from services.im_tools_mcp.tools import fetch_group_analysis_input
from tests.native_helpers import make_context
from flowagent.workflows.chat import build_chat_workflow

pytestmark = pytest.mark.anyio
ARGS = {'conversation_id': 42, 'start': '2026-11-20T00:00:00+08:00', 'end': '2026-11-22T00:00:00+08:00'}


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def message(number, timestamp='2026-11-20T02:00:00Z'):
    return {'id': number, 'created_at': timestamp, 'content': '设备报警', 'sender_id': 7}


async def fetch(pages, arguments=None, **overrides):
    """仅替换网络响应，保留实际翻页/过滤/格式化逻辑。"""
    seen = []

    def handle(request):
        if request.url.path == '/conversations/42':
            return httpx.Response(200, json={'type': 'group', 'members': []})
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=pages[len(seen) - 1])

    settings = SimpleNamespace(**{**Settings(base_url='http://im.invalid').__dict__,
                                  'max_analysis_messages': 1000, 'max_analysis_chars': 120000, **overrides})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='http://im.invalid') as client:
        result = await fetch_group_analysis_input(ImClient('http://im.invalid', 'token', client=client), arguments or ARGS,
                                                   settings=settings)
    return result, seen


@pytest.mark.parametrize('has_more,status,reasons', [(False, 'complete', []), (True, 'partial', ['page_limit'])])
async def test_page_cap_uses_real_has_more(has_more, status, reasons):
    result, _ = await fetch([{'items': [message(1)], 'has_more': has_more}], max_pages_per_segment=1)
    assert result['status'] == status
    assert result['partial_reasons'] == reasons


async def test_out_of_order_times_do_not_hide_later_pages_and_duplicate_ids():
    result, seen = await fetch([
        {'items': [message(10, '2026-11-01T02:00:00Z'), message(11)], 'has_more': True},
        {'items': [message(2), message(11)], 'has_more': False},
    ])
    assert len(seen) == 2 and seen[1]['before_id'] == '10'
    assert [m['message_ref'] for m in result['messages']] == ['m2', 'm11']
    assert result['counts']['fetched_unique'] == 2


@pytest.mark.parametrize('end', [ARGS['end'], '2026-11-21'])
async def test_half_open_window_and_bare_end_date(end):
    result, _ = await fetch([{'items': [message(1, '2026-11-19T16:00:00Z'),
                                       message(2, '2026-11-21T16:00:00Z')], 'has_more': False}], arguments={**ARGS, 'end': end})
    assert [m['message_ref'] for m in result['messages']] == ['m1']
    assert result['window'] == {'start': '2026-11-19T16:00:00+00:00', 'end_exclusive': '2026-11-21T16:00:00+00:00'}


async def test_empty_page_with_more_data_is_explicit_partial():
    result, _ = await fetch([{'items': [], 'has_more': True}])
    assert result['status'] == 'partial'
    assert result['partial_reasons'] == ['pagination_inconsistent']


async def test_malformed_rows_cannot_be_silently_reported_as_an_empty_window():
    with pytest.raises(ImError) as error:
        await fetch([{'items': [None], 'has_more': False}])
    assert error.value.code == 'im_error'


async def test_legacy_page_iterator_still_yields_lists():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={'items': [message(1)], 'has_more': False})), base_url='http://im.invalid') as client:
        pages = [page async for page in ImClient('http://im.invalid', 'token', client=client).iter_message_pages(42)]
    assert pages == [[message(1)]]


@pytest.mark.parametrize('value,missing', [(None, True), (None, False), ('false', False), (0, False)])
async def test_missing_or_non_boolean_page_end_is_not_complete(value, missing):
    page = {'items': [message(1)]}
    if not missing:
        page['has_more'] = value
    with pytest.raises(ImError) as error:
        await fetch([page], max_pages_per_segment=1)
    assert error.value.code == 'im_error'


@pytest.mark.parametrize('bad', [message(1, 'broken'), message(1, '2026-11-20T00:00:00'), message(True)])
async def test_invalid_message_cannot_be_reported_as_complete(bad):
    result, _ = await fetch([{'items': [bad, message(2)], 'has_more': False}])
    assert result['status'] == 'partial'
    assert result['partial_reasons'] == ['invalid_message']
    assert result['counts']['skipped_invalid'] == 1
    assert [m['message_ref'] for m in result['messages']] == ['m2']


@pytest.mark.parametrize('options,reason,count', [({'max_analysis_messages': 10}, 'message_limit', 10),
                                               ({'max_analysis_chars': 1}, 'char_limit', 0)])
async def test_configured_caps_preserve_source_and_included_counts(options, reason, count):
    result, _ = await fetch([{'items': [message(i) for i in range(1, 31)], 'has_more': False}], **options)
    assert result['status'] == 'partial' and reason in result['partial_reasons']
    assert result['counts']['fetched_unique'] == 30
    assert result['counts']['included'] == count


def test_analysis_caps_are_loaded_and_checked():
    env = {'IM_BASE_URL': 'http://im.invalid', 'IM_TOOLS_MAX_ANALYSIS_MESSAGES': '10', 'IM_TOOLS_MAX_ANALYSIS_CHARS': '50'}
    settings = Settings.from_env(env)
    assert getattr(settings, 'max_analysis_messages', None) == 10
    assert getattr(settings, 'max_analysis_chars', None) == 50
    for key in ('IM_TOOLS_MAX_ANALYSIS_MESSAGES', 'IM_TOOLS_MAX_ANALYSIS_CHARS'):
        with pytest.raises(SettingsError):
            Settings.from_env({**env, key: '0'})


@pytest.mark.parametrize('status,code', [(401, 'im_unauthorized'), (403, 'group_not_found'),
                                       (404, 'group_not_found'), (500, 'im_unreachable')])
async def test_im_failure_codes_survive_the_transport(status, code):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(status)),
                                 base_url='http://im.invalid') as client:
        with pytest.raises(ImError) as error:
            await ImClient('http://im.invalid', 'token', client=client).get_conversation(42)
    assert error.value.code == code


@pytest.mark.parametrize('wrapped', [False, True])
async def test_failed_discovery_closes_session_and_does_not_block_chat(monkeypatch, caplog, wrapped):
    closed = []

    class Unavailable:
        def __init__(self, config):
            self.config = config

        async def open(self):
            if wrapped:
                from flowagent.core.contracts import ErrorCode, FlowAgentCoreError
                raise FlowAgentCoreError(ErrorCode.CAPABILITY_UNAVAILABLE, 'connection failed', cause=ConnectionRefusedError())
            raise ConnectionError('do-not-log-sensitive-detail')

        async def close(self):
            closed.append(self.config.name)

    monkeypatch.setattr(assembly, 'McpSession', Unavailable)
    with caplog.at_level(logging.WARNING):
        async with assembly.CompositeTools([McpServerConfig(name='im', url='http://unavailable')]) as tools:
            result = await build_chat_workflow().run({'message': 'hello'}, make_context(tools=tools))
    assert result.status.value == 'completed'
    assert closed == ['im']
    receipt = json.loads(caplog.records[-1].getMessage())
    assert receipt['server'] == 'im' and receipt['code'] == 'CAPABILITY_UNAVAILABLE'
    assert receipt['cause_type'] == ('ConnectionRefusedError' if wrapped else 'ConnectionError')
    assert 'do-not-log-sensitive-detail' not in caplog.text


def test_fetch_receipt_hashes_returned_refs_without_exposing_messages(caplog):
    log = getattr(service_app, '_log_fetch_receipt', None)
    assert callable(log), 'successful fetch needs a verifiable receipt'
    with caplog.at_level(logging.INFO):
        log({'conversation_id': 42, 'window': {'start': ARGS['start']}, 'counts': {'included': 2},
             'partial_reasons': [], 'messages': [{'message_ref': 'm2', 'text': 'private-body'}, {'message_ref': 'm1'}]})
    receipt = json.loads(caplog.records[-1].getMessage())
    assert receipt['event'] == 'group_analysis_input' and receipt['conversation_id'] == 42
    assert receipt['returned_refs_sha256'] == hashlib.sha256(b'["m1","m2"]').hexdigest()
    assert 'private-body' not in caplog.text
