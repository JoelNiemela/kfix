"""p (push despite only pre-existing errors) after Claude's attempt at the test errors didn't solve them."""
import asyncio
import subprocess
from types import SimpleNamespace

from kfix import config, jobs, pipeline
from kfix.jobs import Job
from kfix.verify import VerifyResult


def git(d, *args):
    return subprocess.run(['git', *args], cwd=d, check=True, capture_output=True, text=True).stdout.strip()


def preexisting_tests():
    vr = VerifyResult(name='vp', returncode=1, n_errors=1, errors=['Compile error for a.cpp'], preexisting=[True])
    return {'vp': vr.to_dict()}


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, error_log=tmp_path / 'e.log', problems_dir=tmp_path)
    cfg.logs_dir.mkdir(parents=True)
    d = tmp_path / 'prob'
    d.mkdir()
    git(d, 'init', '-q')
    git(d, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'base')
    (d / 'statement.tex').write_text('fixed typo\n')
    git(d, 'add', '-A')
    git(d, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'Fix typo')
    sha = git(d, 'rev-parse', 'HEAD')
    pushed = []

    async def fake_push(self, job):
        pushed.append((git(d, 'rev-parse', 'HEAD'), git(d, 'status', '--porcelain')))
        job.set_stage(jobs.DONE, 'dry run')
    monkeypatch.setattr(pipeline.Pipeline, 'push', fake_push)
    hooks = SimpleNamespace(changed=lambda j: None, log=lambda j, l: None, failed=lambda j: None,
                            attention=lambda j, m: None)
    job = Job(problem='prob', commit_sha=sha, tested_sha=sha, tests=preexisting_tests(), test_fix_tried=True)
    return pipeline.Pipeline(cfg, hooks), job, d, sha, pushed


def test_review_after_attempt_pushes_tested_commit(tmp_path, monkeypatch):
    pl, job, d, sha, pushed = setup(tmp_path, monkeypatch)
    (d / 'a.cpp').write_text('#include <cassert>\n')          # Claude's (unsolved) attempt: new file
    (d / 'statement.tex').write_text('fixed typo, more\n')  # and an edit
    job.set_stage(jobs.REVIEW)
    assert pl.ignorable_errors(job) == 1
    asyncio.run(pl.push_ignoring_preexisting(job))
    assert pushed == [(sha, '')]                    # exactly the tested commit, nothing else
    assert (d / 'statement.tex').read_text() == 'fixed typo\n' and not (d / 'a.cpp').exists()
    assert job.stage == jobs.DONE and 'ignored' in job.status


def test_not_after_approving_claudes_change(tmp_path, monkeypatch):
    pl, job, d, sha, pushed = setup(tmp_path, monkeypatch)
    job.commit_sha = 'amended-but-not-yet-tested'
    job.set_stage(jobs.REVIEW)
    assert pl.ignorable_errors(job) == 0


def test_review_without_attempt_or_new_errors(tmp_path, monkeypatch):
    pl, job, d, sha, pushed = setup(tmp_path, monkeypatch)
    job.set_stage(jobs.REVIEW)
    job.test_fix_tried = False
    assert pl.ignorable_errors(job) == 0                 # an ordinary review: no tests to go by
    job.test_fix_tried = True
    vr = VerifyResult.from_dict(job.tests['vp'])
    vr.preexisting = [False]
    job.tests = {'vp': vr.to_dict()}
    assert pl.ignorable_errors(job) == 0                 # a NEW error: never


def test_legacy_job_without_tested_sha(tmp_path, monkeypatch):
    pl, job, d, sha, pushed = setup(tmp_path, monkeypatch)
    job.tested_sha = None
    job.stage, job.failed_stage = jobs.FAILED, jobs.TESTING
    assert pl.ignorable_errors(job) == 1
