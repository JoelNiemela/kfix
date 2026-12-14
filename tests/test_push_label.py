"""After a real push kfix labels the issue; a dry run, a missing issue or a gh failure must not label or fail."""
import asyncio
from types import SimpleNamespace

import pytest

from kfix import config, github, jobs, pipeline, runner
from kfix.jobs import Job


class Hooks:
    def __init__(self): self.notes = []
    def changed(self, job): pass
    def log(self, job, line): pass
    def failed(self, job): pass
    def attention(self, job, message): self.notes.append(message)


def push(tmp_path, monkeypatch, *, no_push=False, issue=True, labels=(), gh_fails=False, label='ready for reinstall'):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=no_push, error_log=tmp_path / 'err.log', problems_dir=tmp_path, pushed_label=label)
    for d in (cfg.jobs_dir, cfg.logs_dir):
        d.mkdir(parents=True, exist_ok=True)
    calls = []

    async def fake_git(args, **kw):
        return SimpleNamespace(ok=True, output='')

    async def fake_label(repo, number, lab):
        calls.append((repo, number, lab))
        if gh_fails:
            raise RuntimeError('gh said no')

    async def no(self, job): return False
    async def head(self, job): return 'abc1234567'

    monkeypatch.setattr(runner, 'git', fake_git)
    monkeypatch.setattr(github, 'add_label', fake_label)
    monkeypatch.setattr(pipeline.Pipeline, 'dirty', no)
    monkeypatch.setattr(pipeline.Pipeline, '_head', head)
    hooks = Hooks()
    job = Job(problem='diffrun', target='349', commit_sha='abc1234567',
              issue={'number': 349, 'url': 'u', 'title': 't', 'repo': 'o/tracker', 'labels': list(labels)} if issue else None)
    asyncio.run(pipeline.Pipeline(cfg, hooks).push(job))
    return job, calls, hooks


def test_labels_after_real_push(tmp_path, monkeypatch):
    job, calls, _ = push(tmp_path, monkeypatch)
    assert calls == [('o/tracker', 349, 'ready for reinstall')]
    assert job.stage == jobs.DONE and 'labelled' in job.status
    assert 'ready for reinstall' in job.issue['labels']


@pytest.mark.parametrize('kw', [dict(no_push=True), dict(issue=False), dict(label=''),
                                dict(labels=['statement', 'ready for reinstall'])])
def test_no_label_call(tmp_path, monkeypatch, kw):
    job, calls, _ = push(tmp_path, monkeypatch, **kw)
    assert calls == [] and job.stage == jobs.DONE


def test_label_failure_does_not_fail_the_job(tmp_path, monkeypatch):
    job, calls, hooks = push(tmp_path, monkeypatch, gh_fails=True)
    assert len(calls) == 1 and job.stage == jobs.DONE and 'LABEL FAILED' in job.status
    assert 'failed' in hooks.notes[-1]
