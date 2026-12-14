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
    cfg = config.Config(no_push=True, error_log=tmp_path / 'e.log', problems_dir=tmp_path, test_concurrency=slots,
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
