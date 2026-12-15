"""test_concurrency limits verifier runs (not jobs): a job's verifiers and other jobs' runs share the slots."""
import asyncio
from types import SimpleNamespace

import pytest

from kfix import config, jobs, pipeline, runner
from kfix.jobs import Job
from kfix.verify import VerifyResult


@pytest.mark.parametrize('slots,n_jobs,expect_peak', [(1, 1, 1), (2, 1, 2), (3, 2, 3), (4, 2, 4)])
def test_peak_parallel_runs(tmp_path, monkeypatch, slots, n_jobs, expect_peak):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, review=False, error_log=tmp_path / 'e.log', problems_dir=tmp_path, test_concurrency=slots,
                        verifiers={'v1': ['v1', '{dir}'], 'v2': ['v2', '{dir}']})
    cfg.logs_dir.mkdir(parents=True)
    now = {'n': 0, 'peak': 0}

    async def fake_run(cmd, **kw):
        now['n'] += 1
        now['peak'] = max(now['peak'], now['n'])
        await asyncio.sleep(0.05)
        now['n'] -= 1
        return SimpleNamespace(ok=True, returncode=0, output='')

    async def pushed(self, job): job.stage = jobs.DONE
    monkeypatch.setattr(runner, 'run', fake_run)
    monkeypatch.setattr(pipeline, 'parse_output',
                        lambda name, out, rc: VerifyResult(name=name, returncode=0, n_errors=0))
    monkeypatch.setattr(pipeline.Pipeline, 'push', pushed)
    hooks = SimpleNamespace(changed=lambda j: None, log=lambda j, l: None, failed=lambda j: None,
                            attention=lambda j, m: None)
    pl = pipeline.Pipeline(cfg, hooks)
    js = [Job(problem=f'p{i}') for i in range(n_jobs)]

    async def go():
        await asyncio.gather(*(pl.test(j) for j in js))
    asyncio.run(go())
    assert now['peak'] == expect_peak
    assert all(j.stage == jobs.DONE and set(j.tests) == {'v1', 'v2'} for j in js)


def test_earlier_job_finishes_first(tmp_path, monkeypatch):
    """A failing job's baseline checks must not queue behind later jobs' verifier runs."""
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, review=False, error_log=tmp_path / 'e.log', problems_dir=tmp_path, test_concurrency=2,
                        verifiers={'v1': ['v1', '{dir}'], 'v2': ['v2', '{dir}']})
    cfg.logs_dir.mkdir(parents=True)
    events = []

    async def fake_run(cmd, **kw):
        events.append(('start', cmd[1].rsplit('/', 1)[-1]))
        await asyncio.sleep(0.02)
        return SimpleNamespace(ok=False, returncode=1, output='')

    async def baseline(self, job, vr):
        events.append(('start', job.problem))
        await asyncio.sleep(0.02)
        vr.preexisting = [True]

    async def fail(self, job, stage, message):
        events.append(('end', job.problem))
        job.stage = jobs.FAILED
    monkeypatch.setattr(runner, 'run', fake_run)
    monkeypatch.setattr(pipeline, 'parse_output',
                        lambda name, out, rc: VerifyResult(name=name, returncode=1, n_errors=1, errors=['e']))
    monkeypatch.setattr(pipeline.Pipeline, '_baseline', baseline)
    monkeypatch.setattr(pipeline.Pipeline, '_fail', fail)
    hooks = SimpleNamespace(changed=lambda j: None, log=lambda j, l: None, failed=lambda j: None,
                            attention=lambda j, m: None)
    pl = pipeline.Pipeline(cfg, hooks)
    js = [Job(problem=p, test_fix_tried=True) for p in ('a', 'b', 'c')]
    async def go():
        await asyncio.wait_for(asyncio.gather(*(pl.test(j) for j in js)), 10)
    asyncio.run(go())
    # each job: 2 verifier runs + 2 baselines, all before the next job's first run
    order = [p for kind, p in events if kind == 'start']
    assert order == ['a'] * 4 + ['b'] * 4 + ['c'] * 4
    assert [p for kind, p in events if kind == 'end'] == ['a', 'b', 'c']


def test_slots_priority_and_cancel():
    async def go():
        slots = pipeline.Slots(1)
        got = []
        await slots.acquire(0)

        async def want(prio, name):
            async with slots(prio):
                got.append(name)
                await asyncio.sleep(0)
        late = asyncio.create_task(want(5, 'late'))
        gone = asyncio.create_task(want(0, 'cancelled'))
        early = asyncio.create_task(want(1, 'early'))
        await asyncio.sleep(0)
        gone.cancel()
        await asyncio.sleep(0)
        slots.release()
        await asyncio.gather(late, early, return_exceptions=True)
        assert got == ['early', 'late'] and slots.free == 1
    asyncio.run(go())
