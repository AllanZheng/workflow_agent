"""GA-01～07：原生入口与可复算依据，不以退出码代替业务成功。"""
from types import SimpleNamespace

import pytest

from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, RunInput, Status
from flowagent.core.runner import Runner, RuntimePolicy
from flowagent.workflows.group_analysis import FETCH_TOOL, build_group_analysis_workflow
from flowagent.workflows.group_rules import build_control
from tests.native_helpers import FakeModel, FakeTools, make_context
from tests.test_native_workflows import (
    Q_3D, REF, TARGET, _bad_cls, _cls, _group_inputs, _messages, _payload, _rep, _run_group,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.parametrize('target', [{'conversation_id': 42}, SimpleNamespace(conversation_id=42)])
async def test_native_target_and_classification_are_public(target):
    result, model, tools = await _run_group(
        [_cls({'m1': '风险类', 'm2': '建议类'}), _rep(['m1'])],
        _group_inputs(Q_3D, target=target, model_args={'conversation_id': 999}),
        payload=_payload(_messages(('m1', '设备报警'), ('m2', '建议巡检'))))
    assert result.status is Status.COMPLETED
    assert tools.calls[0][1]['conversation_id'] == 42 and len(tools.calls) == 1
    analysis = result.to_public_dict()['output']['analysis_result']
    assert analysis['received_refs'] == ['m1', 'm2']
    assert analysis['assignments'] == [
        {'message_ref': 'm1', 'category': '风险类'}, {'message_ref': 'm2', 'category': '建议类'}]
    assert analysis['failed_refs'] == []
    assert [row['count'] for row in analysis['statistics']['categories']] == [1, 1]
    assert [row['ratio'] for row in analysis['statistics']['categories']] == [50.0, 50.0]
    assert model.call_count == 2


@pytest.mark.parametrize('value', [True, '42', 0, -1])
def test_invalid_supplied_target_is_not_coerced(value):
    with pytest.raises(FlowAgentCoreError) as error:
        build_control(original_question=Q_3D, trusted_target={'conversation_id': value}, reference_time=REF)
    assert error.value.code is ErrorCode.INVALID_INPUT


async def test_missing_target_needs_input_without_business_calls():
    result, model, tools = await _run_group([], _group_inputs(Q_3D), payload=_payload([]))
    assert result.status is Status.NEEDS_INPUT
    assert tools.calls == [] and model.call_count == 0


async def test_disabled_native_group_never_becomes_autonomous_success():
    model = FakeModel(default_text='should not count as group analysis')
    runner = Runner(workflows={'group_analysis': build_group_analysis_workflow()},
                    context_factory=lambda: make_context(model=model),
                    policy=RuntimePolicy(workflow_enabled={'group_analysis': False}))
    result = await runner.run(RunInput(workflow='group_analysis', inputs={'message': Q_3D}))
    assert result.status in (Status.DEGRADED, Status.FAILED)
    assert result.recovery['primary_error']['code'] == 'CAPABILITY_UNAVAILABLE'
    assert model.call_count <= 1


async def test_partial_classification_partitions_all_received_messages():
    payload = _payload(_messages(('m1', '设备报警'), ('m2', '建议巡检'), ('m3', '长' * 13000)))
    result, _, _ = await _run_group(
        [_cls({'m1': '风险类'}), _bad_cls(), _bad_cls(), _rep(['m1'])],
        _group_inputs(Q_3D, target=TARGET), payload=payload, cfg={'batch_messages': 1})
    analysis = result.output['analysis_result']
    assert result.status is Status.PARTIAL
    assert analysis['received_refs'] == ['m1', 'm2', 'm3']
    assert analysis['failed_refs'] == ['m2']
    assert analysis['assignments'] == [{'message_ref': 'm1', 'category': '风险类'}]
    coverage = analysis['coverage']
    assert (coverage['received_unique'], coverage['classified'], coverage['failed'], coverage['unprocessed']) == (3, 1, 1, 1)
    assert coverage['unprocessed_detail'] == [{'message_ref': 'm3', 'reason': 'message_too_large'}]


async def test_empty_window_exports_empty_evidence_without_model():
    result, model, _ = await _run_group([], _group_inputs(Q_3D, target=TARGET), payload=_payload([]))
    analysis = result.output['analysis_result']
    assert analysis['received_refs'] == analysis['assignments'] == analysis['failed_refs'] == []
    assert result.status is Status.COMPLETED and model.call_count == 0


def test_date_only_request_includes_the_last_calendar_day():
    control = build_control(
        original_question='分析本群2026年11月20日到2026年11月21日，按风险类、建议类统计',
        trusted_target=TARGET, reference_time=REF)
    assert control.start == '2026-11-20T00:00:00+08:00'
    assert control.end_exclusive == '2026-11-22T00:00:00+08:00'


async def test_duplicate_source_refs_are_rejected_instead_of_falsifying_coverage():
    model = FakeModel([_cls({'m1': '风险类'})])
    payload = _payload(_messages(('m1', '报警'), ('m1', '重复')))
    tools = FakeTools(catalog=[{'name': FETCH_TOOL}], results={FETCH_TOOL: payload})
    ctx = make_context(model=model, tools=tools)
    with pytest.raises(FlowAgentCoreError) as error:
        await build_group_analysis_workflow().run(_group_inputs(Q_3D, target=TARGET), ctx)
    assert error.value.code is ErrorCode.OUTPUT_INVALID
    assert model.call_count == 0
