"""失败清队列和慢消费者也必须获得连续事件号。"""
import asyncio

import pytest

from flowagent.core.contracts import ErrorCode, EventKind, FlowAgentCoreError, RunInput, WorkflowSpec
from flowagent.core.runner import Runner
from tests.native_helpers import make_context


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.anyio
@pytest.mark.parametrize('pause_after_start', [False, True])
async def test_failed_stream_preserves_start_and_contiguous_delivery(pause_after_start):
    resume, finished = asyncio.Event(), asyncio.Event()
    ctx = make_context()

    class ObservedRunner(Runner):
        async def execute(self, *args, **kwargs):
            # 等到终态确实入队，而不是提前在资源关闭时唤醒消费者。
            result = await super().execute(*args, **kwargs)
            finished.set()
            return result

    async def fail(inputs, context):
        if pause_after_start:
            await resume.wait()
        context.emit(EventKind.STEP_STARTED, {'name': 'failure'})
        raise FlowAgentCoreError(ErrorCode.OUTPUT_INVALID, 'expected failure')

    runner = ObservedRunner(workflows={'example': WorkflowSpec(name='example', run=fail)},
                    context_factory=lambda: ctx, fallback_owner='caller')
    stream = runner.stream(RunInput(workflow='example'))
    events = []
    if pause_after_start:
        events.append(await anext(stream))
        resume.set()
        await asyncio.wait_for(finished.wait(), 3)
    events.extend([event async for event in stream])
    assert events[0].kind is EventKind.RUN_STARTED
    assert [event.seq for event in events] == list(range(len(events)))
    assert events[-1].kind is EventKind.RUN_FINISHED
    assert events[-1].data['result']['status'] == 'failed'
