"""Semantic review in the test gate, and Claude's test-fix attempt as a commit of its own."""
import asyncio
import json
import subprocess
from types import SimpleNamespace

from kfix import config, jobs, pipeline, review, runner
from kfix.jobs import Job
from kfix.verify import VerifyResult

real_run = runner.run


def git(d, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=d, check=True,
                          capture_output=True, text=True).stdout.strip()


class Hooks:
    def __init__(self): self.lines = []
    def changed(self, job): pass
    def log(self, job, line): self.lines.append(line)
    def failed(self, job): pass
    def attention(self, job, message): pass


def setup(tmp_path, monkeypatch, *, verdict='OK', verifier_errors=0, claude_reply=None):
    """A real git repo with the fix committed; verifiers, the reviewer and Claude are faked."""
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, error_log=tmp_path / 'e.log', problems_dir=tmp_path,
                        lessons_file=tmp_path / 'lessons.md', verifiers={'vp': ['vp', '{dir}']})
    for d in (cfg.jobs_dir, cfg.logs_dir, cfg.render_dir):
        d.mkdir(parents=True, exist_ok=True)
    d = tmp_path / 'prob'
    d.mkdir()
    git(d, 'init', '-q')
    (d / 'statement.tex').write_text('teh cat\n')
    (d / 'sol.py').write_text('print "x"\n')
    git(d, 'add', '-A')
    git(d, 'commit', '-q', '-m', 'base')
    base = git(d, 'rev-parse', 'HEAD')
    (d / 'statement.tex').write_text('the cat\n')
    git(d, 'commit', '-qam', 'Fix typo in problem statement: "teh" to "the"')
    state = {'prompts': [], 'pushed': [], 'errors': verifier_errors}

    async def fake_run(cmd, **kw):
        if cmd[0] == 'claude' and '--disallowedTools' in cmd:  # the reviewer
            state['prompts'].append(cmd[cmd.index('-p') + 1])
            v = verdict() if callable(verdict) else verdict
            text = f'Looks fine.\nVERDICT: {v}' if v else 'I could not decide.'
            kw['on_line'](json.dumps({'type': 'result', 'subtype': 'success', 'result': text, 'is_error': False}))
            return SimpleNamespace(ok=True, returncode=0, output='')
        if cmd[0] == 'claude':  # the test-fix attempt
            (d / 'sol.py').rename(d / 'sol.py2')
            kw['on_line'](json.dumps({'type': 'result', 'subtype': 'success', 'result': claude_reply,
                                      'session_id': 's', 'is_error': False}))
            return SimpleNamespace(ok=True, returncode=0, output='')
        if cmd[0] == 'vp':
            return SimpleNamespace(ok=True, returncode=1 if state['errors'] else 0, output='')
        return await real_run(cmd, **kw)

    def fake_parse(name, output, rc):
        n = state['errors']
        return VerifyResult(name=name, returncode=1 if n else 0, n_errors=n, errors=['sol.py: SyntaxError'] * n)

    async def baseline(self, job, vr): vr.preexisting = [True] * len(vr.errors)

    async def fake_push(self, job):
        state['pushed'].append(git(d, 'log', '--reverse', '--format=%s', f'{base}..HEAD').splitlines())
        job.set_stage(jobs.DONE, 'dry run')

    monkeypatch.setattr(runner, 'run', fake_run)
    monkeypatch.setattr(pipeline, 'parse_output', fake_parse)
    monkeypatch.setattr(pipeline.Pipeline, '_baseline', baseline)
    monkeypatch.setattr(pipeline.Pipeline, 'push', fake_push)
    job = Job(problem='prob', base_sha=base, commit_sha=git(d, 'rev-parse', 'HEAD'),
              commit_msg='Fix typo in problem statement: "teh" to "the"',
              issue={'number': 1, 'title': 'prob: typo teh', 'body': 'teh → the', 'url': 'u', 'labels': []})
    return pipeline.Pipeline(cfg, Hooks()), job, state, d, base


# ---- review -----------------------------------------------------------------
def test_parse():
    assert review.parse('x\nVERDICT: OK') == 'OK'
    assert review.parse('VERDICT: PROBLEM\n...\n**VERDICT: INCOMPLETE**') == 'INCOMPLETE'
    assert review.parse('no verdict') is None and review.parse('VERDICT: MAYBE') is None


def test_ok_review_pushes(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.DONE and job.review['verdict'] == 'OK'
    (prompt,) = state['prompts']
    assert 'teh → the' in prompt and 'message: Fix typo in problem statement' in prompt and '+the cat' in prompt


def test_objection_blocks_and_p_overrides(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verdict='INCOMPLETE')
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING and 'INCOMPLETE' in job.error
    assert state['pushed'] == [] and pl.override_summary(job) == "the review's verdict INCOMPLETE"
    asyncio.run(pl.push_ignoring_preexisting(job))
    assert job.stage == jobs.DONE and 'INCOMPLETE ignored' in job.status


def test_unfinished_review_blocks(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verdict=None)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and 'did not finish' in job.error
    assert pl.override_summary(job) == 'the unfinished review'


def test_ok_reused_objection_rechecked(tmp_path, monkeypatch):
    verdicts = iter(['PROBLEM', 'OK', 'OK'])
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verdict=lambda: next(verdicts))
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED
    asyncio.run(pl.retry(job))        # R: an objection is asked again
    assert job.stage == jobs.DONE and len(state['prompts']) == 2
    job.set_stage(jobs.TESTING)
    asyncio.run(pl.test(job))         # same commit, OK verdict: reused
    assert len(state['prompts']) == 2


def test_new_error_never_overridable_by_review_path(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verdict='PROBLEM', verifier_errors=1)
    pl.cfg.auto_test_fix = False

    async def baseline(self, job, vr): vr.preexisting = [False]
    monkeypatch.setattr(pipeline.Pipeline, '_baseline', baseline)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and 'PROBLEM' in job.error and pl.override_summary(job) == ''


# ---- the test-fix attempt is a commit of its own ------------------------------
def test_attempt_becomes_second_commit(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verifier_errors=1,
                                    claude_reply='Renamed.\nCOMMIT: Rename Python 2 submission from .py to .py2')
    job.commit_msg_user = 'Fix typo in problem statement: "teh" to "the"'
    asyncio.run(pl.test(job))
    assert job.stage == jobs.REVIEW and job.stack_commit and job.commit_msg_user is None
    info = asyncio.run(pl.diff(job))
    assert info.base == 'HEAD' and 'sol.py' in info.text and 'the cat' not in info.text  # only the new commit
    state['errors'] = 0
    asyncio.run(pl.approve(job, 'Rename Python 2 submission from .py to .py2'))
    assert state['pushed'] == [['Fix typo in problem statement: "teh" to "the"',
                                'Rename Python 2 submission from .py to .py2']]
    assert not job.stack_commit
    assert 'message: Rename Python 2' in state['prompts'][-1] and 'message: Fix typo' in state['prompts'][-1]


def test_amend_when_claude_corrected_the_fix(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verifier_errors=1,
                                    claude_reply='The fix itself was wrong.\nAMEND: Fix typo and rename solution')
    asyncio.run(pl.test(job))
    assert job.stage == jobs.REVIEW and not job.stack_commit and job.claude_result == 'COMMIT: Fix typo and rename solution'
    state['errors'] = 0
    asyncio.run(pl.approve(job, 'Fix typo and rename solution'))
    assert state['pushed'] == [['Fix typo and rename solution']]


def test_attempt_without_message_never_reuses_fix_message(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, verifier_errors=1, claude_reply='Renamed it.')
    job.claude_result = 'COMMIT: Fix typo in problem statement: "teh" to "the"'
    asyncio.run(pl.test(job))
    assert job.stack_commit and job.claude_result == 'COMMIT: Fix errors found by verifyproblem'
