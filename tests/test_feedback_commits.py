"""Feedback (f) on a committed fix: a commit of its own unless Claude says AMEND, and Claude gets the
current test errors when the tests failed (the justenoughwater bug: the repair commit was amended and
its message replaced by one describing only the new change)."""
import asyncio

from kfix import jobs, runner
from kfix.verify import VerifyResult

from test_review_and_commits import setup


def failed_tests(job):
    job.set_stage(jobs.FAILED)
    job.failed_stage = jobs.TESTING
    vr = VerifyResult(name='vp', returncode=1, n_errors=1, errors=['Compile error for accepted/a.cpp: assert not declared'])
    vr.preexisting = [True]
    job.tests = {'vp': vr.to_dict() if hasattr(vr, 'to_dict') else vars(vr)}
    job.claude_session = 's'


def spy(monkeypatch):
    sent = []
    inner = runner.run

    async def run(cmd, **kw):
        if cmd[0] == 'claude' and '--disallowedTools' not in cmd:
            sent.append(cmd[cmd.index('-p') + 1])
        return await inner(cmd, **kw)
    monkeypatch.setattr(runner, 'run', run)
    return sent


def test_feedback_after_commit_stacks_and_sees_errors(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, claude_reply='Done.\nCOMMIT: Rename Python 2 submission to .py2')
    sent = spy(monkeypatch)
    failed_tests(job)
    asyncio.run(pl.run_claude(job, feedback='Can you fix the compile errors?'))
    (prompt,) = sent
    assert prompt.startswith('Can you fix the compile errors?')
    assert 'assert not declared' in prompt and 'AMEND:' in prompt
    assert job.stage == jobs.REVIEW and job.stack_commit
    asyncio.run(pl.approve(job, 'Rename Python 2 submission to .py2'))
    assert state['pushed'] == [['Fix typo in problem statement: "teh" to "the"', 'Rename Python 2 submission to .py2']]


def test_feedback_amend_folds_into_last_commit(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, claude_reply='Corrected.\nAMEND: Fix typo and rename solution')
    failed_tests(job)
    asyncio.run(pl.run_claude(job, feedback='fix it'))
    assert not job.stack_commit and job.claude_result == 'COMMIT: Fix typo and rename solution'
    asyncio.run(pl.approve(job, 'Fix typo and rename solution'))
    assert state['pushed'] == [['Fix typo and rename solution']]


def test_feedback_without_message_never_reuses_earlier_message(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, claude_reply='Renamed it.')
    job.claude_result = 'COMMIT: Fix typo in problem statement: "teh" to "the"'
    failed_tests(job)
    asyncio.run(pl.run_claude(job, feedback='fix it'))
    assert job.stack_commit and job.claude_result is None


def test_feedback_before_any_commit_unchanged(tmp_path, monkeypatch):
    pl, job, state, d, base = setup(tmp_path, monkeypatch, claude_reply='Edited.\nCOMMIT: Fix typo')
    sent = spy(monkeypatch)
    job.commit_sha = None
    job.claude_session = 's'
    asyncio.run(pl.run_claude(job, feedback='also this'))
    assert sent == ['also this'] and not job.stack_commit


def test_empty_stacked_commit_is_skipped(tmp_path, monkeypatch):
    """regskylt: approving with stack_commit set but nothing changed failed at 'git commit'."""
    pl, job, state, d, base = setup(tmp_path, monkeypatch)
    job.stack_commit = True
    assert asyncio.run(pl.commit(job, 'whatever')) and not job.stack_commit


def test_approving_a_clean_tree_keeps_the_commit_message(tmp_path, monkeypatch):
    """regskylt: approving with nothing to commit amended the commit with the pre-filled issue title."""
    import subprocess
    pl, job, state, d, base = setup(tmp_path, monkeypatch)
    before = subprocess.run(['git', 'log', '-1', '--format=%H %s'], cwd=d, capture_output=True, text=True).stdout
    assert asyncio.run(pl.commit(job, 'prob: typo teh (issue title)'))
    after = subprocess.run(['git', 'log', '-1', '--format=%H %s'], cwd=d, capture_output=True, text=True).stdout
    assert before == after


def test_typed_message_still_rewords_a_clean_commit(tmp_path, monkeypatch):
    import subprocess
    pl, job, state, d, base = setup(tmp_path, monkeypatch)
    job.commit_msg_user = 'Reworded by me'
    assert asyncio.run(pl.commit(job, 'Reworded by me'))
    assert subprocess.run(['git', 'log', '-1', '--format=%s'], cwd=d, capture_output=True, text=True).stdout.strip() == 'Reworded by me'
