"""The Diff tab keeps the earlier fix commit visible while a new commit is stacked on top of it."""
import asyncio
import subprocess

from kfix import config, pipeline
from kfix.jobs import Job


def git(d, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args], cwd=d, check=True,
                          capture_output=True, text=True).stdout.strip()


class Hooks:
    def changed(self, job): pass
    def log(self, job, line): pass
    def failed(self, job): pass
    def attention(self, job, message): pass


def make(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, error_log=tmp_path / 'e.log', problems_dir=tmp_path,
                        lessons_file=tmp_path / 'lessons.md')
    d = tmp_path / 'prob'
    d.mkdir()
    git(d, 'init', '-q')
    (d / 'statement.tex').write_text('teh cat\n')
    (d / 'sol.py').write_text('print "x"\n')
    git(d, 'add', '-A')
    git(d, 'commit', '-q', '-m', 'base')
    base = git(d, 'rev-parse', 'HEAD')
    (d / 'statement.tex').write_text('the cat\n')
    git(d, 'commit', '-qam', 'fix')
    job = Job(problem='prob', base_sha=base, commit_sha=git(d, 'rev-parse', 'HEAD'))
    return pipeline.Pipeline(cfg, Hooks()), job, d


def test_stacked_commit_shows_earlier_commit_too(tmp_path, monkeypatch):
    p, job, d = make(tmp_path, monkeypatch)
    job.stack_commit = True
    (d / 'sol.py').write_text('print("x")\n')  # the test-fix attempt, not committed yet
    info = asyncio.run(p.diff(job))
    assert 'sol.py' in info.text and 'statement.tex' not in info.text  # next commit: only the new change
    assert info.committed is not None
    assert 'statement.tex' in info.committed.text and 'sol.py' not in info.committed.text


def test_single_commit_has_no_separate_part(tmp_path, monkeypatch):
    p, job, d = make(tmp_path, monkeypatch)
    info = asyncio.run(p.diff(job))
    assert 'statement.tex' in info.text and info.committed is None


def test_stale_commit_sha_still_shows_whole_fix(tmp_path, monkeypatch):
    """HEAD rewritten outside kfix (e.g. a message amended by hand): job.commit_sha is stale."""
    p, job, d = make(tmp_path, monkeypatch)
    git(d, 'commit', '-q', '--amend', '-m', 'fix, reworded by hand')
    assert job.commit_sha != git(d, 'rev-parse', 'HEAD')
    info = asyncio.run(p.diff(job))
    assert 'statement.tex' in info.text and info.base == job.base_sha


def test_placeholder_commit_line_is_no_message():
    from kfix.commitmsg import from_claude
    assert from_claude('Nothing to do.\nCOMMIT: (none — no changes made)') is None
    assert from_claude('COMMIT: N/A') is None
    assert from_claude('COMMIT: Normalize line endings') == 'Normalize line endings'


def test_rewritten_head_is_adopted_as_the_fix(tmp_path, monkeypatch):
    """regskylt: after a hand-amended commit, r (ready) must still move the job to review."""
    p, job, d = make(tmp_path, monkeypatch)
    git(d, 'commit', '-q', '--amend', '-m', 'fix, reworded by hand')
    head = git(d, 'rev-parse', 'HEAD')
    assert asyncio.run(p.has_fix(job)) and job.commit_sha == head


def test_head_back_at_base_is_not_a_fix(tmp_path, monkeypatch):
    p, job, d = make(tmp_path, monkeypatch)
    git(d, 'reset', '-q', '--hard', job.base_sha)
    old = job.commit_sha
    assert not asyncio.run(p.has_fix(job)) and job.commit_sha == old
