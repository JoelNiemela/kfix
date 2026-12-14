"""Interrupting headless Claude: running (a real process group is killed) or queued (never starts)."""
import asyncio

from kfix import claude, config, jobs, pipeline
from kfix.jobs import Job


class Hooks:
    def __init__(self): self.lines = []
    def changed(self, job): pass
    def log(self, job, line): self.lines.append(line)
    def failed(self, job): pass
    def attention(self, job, message): pass


def make(tmp_path, monkeypatch, *, dirty=False, concurrency=1):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, error_log=tmp_path / 'err.log', problems_dir=tmp_path,
                        lessons_file=tmp_path / 'lessons.md', claude_concurrency=concurrency)
    for d in (cfg.jobs_dir, cfg.logs_dir, cfg.render_dir):
        d.mkdir(parents=True, exist_ok=True)
    pid_file = tmp_path / 'child.pid'
    # a "Claude" that starts a child (like a Bash tool call) and never finishes on its own
    monkeypatch.setattr(claude, 'headless_cmd',
                        lambda *a, **k: ['sh', '-c', f'sleep 60 & echo $! > {pid_file}; wait'])

    async def is_dirty(self, job): return dirty
    monkeypatch.setattr(pipeline.Pipeline, 'dirty', is_dirty)
    monkeypatch.setattr(pipeline.Pipeline, 'has_fix', is_dirty)
    for name in ('a', 'b'):
        (tmp_path / name).mkdir()
    return pipeline.Pipeline(cfg, Hooks()), pid_file


def alive(pid: int) -> bool:
    import time
    for _ in range(100):  # the signal is sent; give the orphaned child a moment to exit
        if not _alive(pid):
            return False
        time.sleep(0.02)
    return True


def _alive(pid: int) -> bool:
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().split()[2] != 'Z'
    except FileNotFoundError:
        return False


async def started(pl, job, pid_file):
    for _ in range(200):
        if job.problem in pl._claude_procs and pid_file.exists() and pid_file.read_text().strip():
            return
        await asyncio.sleep(0.02)
    raise AssertionError('fake claude did not start')


def test_interrupt_running_kills_group(tmp_path, monkeypatch):
    pl, pid_file = make(tmp_path, monkeypatch)
    job = Job(problem='a', claude_session='s1')

    async def go():
        task = asyncio.create_task(pl.run_claude(job))
        await started(pl, job, pid_file)
        assert pl.claude_running(job)
        await pl.interrupt_claude(job)
        await asyncio.wait_for(task, 10)
    asyncio.run(go())
    assert job.stage == jobs.FIXING and job.status == 'Claude interrupted'
    assert not alive(int(pid_file.read_text()))
    assert job.claude_session == 's1' and not pl._interrupted and not pl._claude_procs


def test_interrupt_keeps_changes_for_review(tmp_path, monkeypatch):
    pl, pid_file = make(tmp_path, monkeypatch, dirty=True)
    job = Job(problem='a')

    async def go():
        task = asyncio.create_task(pl.run_claude(job))
        await started(pl, job, pid_file)
        await pl.interrupt_claude(job)
        await asyncio.wait_for(task, 10)
    asyncio.run(go())
    assert job.stage == jobs.REVIEW and job.status == 'Claude interrupted'


def test_interrupt_queued_never_starts(tmp_path, monkeypatch):
    pl, pid_file = make(tmp_path, monkeypatch)
    first, queued = Job(problem='a'), Job(problem='b')

    async def go():
        t1 = asyncio.create_task(pl.run_claude(first))
        await started(pl, first, pid_file)
        t2 = asyncio.create_task(pl.run_claude(queued))
        await asyncio.sleep(0.05)
        assert queued.status == 'queued'
        await pl.interrupt_claude(queued)
        await pl.interrupt_claude(first)
        await asyncio.wait_for(asyncio.gather(t1, t2), 10)
    asyncio.run(go())
    assert queued.stage == jobs.FIXING and 'b' not in pl._claude_procs
    assert not any('sleep' in l for l in pl.hooks.lines if l.startswith('$') and 'b' in l)


def test_interrupted_test_fix_fails_testing(tmp_path, monkeypatch):
    pl, pid_file = make(tmp_path, monkeypatch)
    job = Job(problem='a', claude_session='s1')

    async def fail(self, job, stage, message):
        job.stage, job.failed_stage, job.error = jobs.FAILED, stage, message
    monkeypatch.setattr(pipeline.Pipeline, '_fail', fail)

    async def go():
        task = asyncio.create_task(pl.run_claude(job, test_errors=('errs', 'vp: 1 errors')))
        await started(pl, job, pid_file)
        await pl.interrupt_claude(job)
        await asyncio.wait_for(task, 10)
    asyncio.run(go())
    assert job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING and 'interrupted' in job.error
