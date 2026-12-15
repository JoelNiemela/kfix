"""Shared lessons file, and Claude's one automatic attempt at the errors of a failed test run."""
import asyncio
from types import SimpleNamespace

from kfix import claude, config, jobs, lessons, pipeline, runner
from kfix.jobs import Job
from kfix.verify import VerifyResult


# ---- lessons --------------------------------------------------------------
def test_seeded_and_read(tmp_path):
    f = tmp_path / 'd' / 'lessons.md'
    lessons.ensure(f)
    text = lessons.read(f)
    assert '.py2' in text and '# kfix lessons' not in text


def test_parse_and_append_dedups(tmp_path):
    f = tmp_path / 'lessons.md'
    lessons.ensure(f)
    found = lessons.from_claude('Fixed it.\nLESSON: `\\bf` is not MathJax.\nLESSON: Use \\textbf.\nCOMMIT: Fix x')
    assert found == ['`\\bf` is not MathJax.', 'Use \\textbf.']
    assert lessons.from_claude('LESSON: `wrapped`') == ['wrapped']
    assert lessons.append(f, found, 'p1') == found
    assert lessons.append(f, ['use  \\TEXTBF.'], 'p2') == []  # same lesson, other case/spacing
    body = f.read_text()
    assert body.count('Use \\textbf.') == 1 and '[' in body and 'p1]' in body
    assert lessons.from_claude(None) == [] and lessons.append(f, [], 'p') == []


def test_prompts_mention_lessons(tmp_path):
    p = claude.build_prompt('x', tmp_path, None, tmp_path, '- known lesson')
    assert '- known lesson' in p and 'LESSON:' in p
    pi = claude.build_prompt('x', tmp_path, None, tmp_path, '', tmp_path / 'l.md', interactive=True)
    assert str(tmp_path / 'l.md') in pi
    cmd = claude.interactive_cmd(pi, tmp_path / 'r', lessons_dir=tmp_path)
    assert cmd[1] == pi and cmd.count('--add-dir') == 2


# ---- test-fix attempt -------------------------------------------------------
class Hooks:
    def __init__(self): self.lines = []
    def changed(self, job): pass
    def log(self, job, line): self.lines.append(line)
    def failed(self, job): pass
    def attention(self, job, message): pass


def setup(tmp_path, monkeypatch, *, claude_changes: bool, fails_again=False):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, review=False, error_log=tmp_path / 'err.log', problems_dir=tmp_path,
                        lessons_file=tmp_path / 'lessons.md', verifiers={'vp': ['vp', '{dir}']})
    for d in (cfg.jobs_dir, cfg.logs_dir, cfg.render_dir):
        d.mkdir(parents=True, exist_ok=True)
    state = {'dirty': False, 'claude_cmds': [], 'tests': 0}

    async def fake_run(cmd, **kw):
        if cmd[0] == 'claude':
            state['claude_cmds'].append(cmd)
            if claude_changes:
                state['dirty'] = True
            result = ('Renamed the validator.\nLESSON: Check validators for Python 2.\nCOMMIT: Fix typo and validator'
                      if claude_changes else 'Needs a human.')
            on = kw['on_line']
            on('{"type": "result", "subtype": "success", "result": %s, "session_id": "s2", "is_error": false}' % __import__('json').dumps(result))
            return SimpleNamespace(ok=True, returncode=0, output='')
        state['tests'] += 1
        return SimpleNamespace(ok=False, returncode=1, output='')

    def fake_parse(name, output, rc):
        return VerifyResult(name=name, returncode=1, n_errors=1, errors=['validator.py: SyntaxError: print x'])

    async def baseline(self, job, vr): vr.preexisting = [True]
    async def dirty(self, job): return state['dirty']
    async def ready(self, job):
        job.set_stage(jobs.REVIEW)
        return True

    monkeypatch.setattr(runner, 'run', fake_run)
    monkeypatch.setattr(pipeline, 'parse_output', fake_parse)
    monkeypatch.setattr(pipeline.Pipeline, '_baseline', baseline)
    monkeypatch.setattr(pipeline.Pipeline, 'dirty', dirty)
    monkeypatch.setattr(pipeline.Pipeline, 'ready', ready)
    monkeypatch.setattr(pipeline.Pipeline, '_fail', _fake_fail)
    job = Job(problem='p', commit_sha='abc', claude_session='s1', claude_result='COMMIT: Fix typo')
    return pipeline.Pipeline(cfg, Hooks()), job, state, cfg


async def _fake_fail(self, job, stage, message):
    job.stage, job.failed_stage, job.error = jobs.FAILED, stage, message


def test_claude_gets_one_attempt(tmp_path, monkeypatch):
    pl, job, state, cfg = setup(tmp_path, monkeypatch, claude_changes=True)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.REVIEW and job.test_fix_tried
    (cmd,) = state['claude_cmds']
    assert '--resume' in cmd and 's1' in cmd
    prompt = cmd[cmd.index('-p') + 1]
    assert '[pre-existing] validator.py: SyntaxError' in prompt and 'Never delete' in prompt
    assert job.claude_result.endswith('COMMIT: Fix typo and validator')
    assert 'Check validators for Python 2.' in cfg.lessons_file.read_text()
    # the second failure is final: no second attempt
    state['dirty'] = False
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING and len(state['claude_cmds']) == 1


def test_attempt_without_changes_fails_testing(tmp_path, monkeypatch):
    pl, job, state, _ = setup(tmp_path, monkeypatch, claude_changes=False)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING
    assert 'changed nothing' in job.error and 'Needs a human.' in job.error
    assert job.claude_result == 'COMMIT: Fix typo'  # no COMMIT line in the attempt: keep the old one


def test_disabled(tmp_path, monkeypatch):
    pl, job, state, cfg = setup(tmp_path, monkeypatch, claude_changes=True)
    cfg.auto_test_fix = False
    asyncio.run(pl.test(job))
    assert job.stage == jobs.FAILED and state['claude_cmds'] == []


def test_attempt_error_after_changes_goes_to_review(tmp_path, monkeypatch):
    pl, job, state, _ = setup(tmp_path, monkeypatch, claude_changes=True)

    async def fake_run(cmd, **kw):
        if cmd[0] == 'claude':
            state['dirty'] = True
            kw['on_line']('{"type": "result", "subtype": "error_max_turns", "result": "ran out", "is_error": true}')
            return SimpleNamespace(ok=False, returncode=1, output='')
        return SimpleNamespace(ok=False, returncode=1, output='')
    monkeypatch.setattr(runner, 'run', fake_run)
    asyncio.run(pl.test(job))
    assert job.stage == jobs.REVIEW
