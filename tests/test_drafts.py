"""Draft issues: search → DRAFT jobs; filed only when the user accepts and confirms."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from kfix import config, drafts, github, jobs, pipeline, runner
from kfix.jobs import Job


def draft_line(problem='abc', title=None, desc='"teh cat"', labels=('statement',)):
    return 'DRAFT: ' + json.dumps({'problem': problem, 'title': title or f'{problem}: typo "teh" should be "the"',
                                   'description': desc, 'labels': list(labels)})


# ---- parsing and formatting -------------------------------------------------
def test_parse():
    text = '\n'.join([draft_line(), 'DRAFT: {not json', draft_line('x', title='other: wrong prefix'),
                      draft_line('Bad'), '`' + draft_line('def') + '`', 'prose'])
    got = drafts.parse(text)
    assert [d['problem'] for d in got] == ['abc', 'def'] and got[0]['labels'] == ['statement']


def test_body_escapes_and_structure():
    body = drafts.issue_body('- missing comma\n  "$1,000$" in #12 @someone\nplain')
    assert body.startswith("### What's wrong?\n\n- missing comma\n  ")
    assert '<span>$</span>1,000<span>$</span>' in body and '<span>#</span>12' in body and '<span>@</span>someone' in body
    assert body.endswith("- [ ] I'm willing to implement the fix myself\n")


def test_text_roundtrip_and_validation():
    d = {'title': 'abc: typo', 'description': 'line 1\n  line 2', 'labels': ['statement', 'data']}
    assert drafts.from_text(drafts.to_text(d), 'abc') == d
    with pytest.raises(ValueError):
        drafts.from_text('xyz: typo\n\ntext', 'abc')
    with pytest.raises(ValueError):
        drafts.from_text('abc: typo\n\n', 'abc')


def test_search_tools_are_read_only():
    cmd = drafts.cmd('p', 'sonnet')
    allowed = cmd[cmd.index('--allowedTools') + 1].split(',')
    assert not {'Edit', 'Write'} & set(allowed)
    assert not [t for t in allowed if t.startswith('Bash(gh') and not t.startswith(('Bash(gh issue list', 'Bash(gh issue view', 'Bash(gh repo list', 'Bash(gh label list'))]
    assert 'Bash(gh issue create:*)' in cmd[cmd.index('--disallowedTools') + 1]


# ---- search and accept --------------------------------------------------------
class Hooks:
    def __init__(self): self.notes = []
    def changed(self, job): pass
    def log(self, job, line): pass
    def failed(self, job): pass
    def attention(self, job, message): self.notes.append(message)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'STATE_DIR', tmp_path / 'state')
    cfg = config.Config(no_push=True, error_log=tmp_path / 'e.log', problems_dir=tmp_path, search_max_drafts=3,
                        lessons_file=tmp_path / 'l.md')
    for d in (cfg.jobs_dir, cfg.logs_dir, cfg.render_dir):
        d.mkdir(parents=True, exist_ok=True)
    filed = []

    async def create_issue(repo, title, body, labels):
        filed.append((repo, title, body, labels))
        return f'https://github.com/{repo}/issues/900', 900

    async def fetch_issue(repo, number):
        return {'number': number, 'title': filed[-1][1], 'body': filed[-1][2], 'url': 'u', 'labels': ['statement'], 'repo': repo}

    async def open_issues(repo):
        return [{'title': 'old: typo "a" should be "b"', 'number': 1}]

    monkeypatch.setattr(github, 'create_issue', create_issue)
    monkeypatch.setattr(github, 'fetch_issue', fetch_issue)
    monkeypatch.setattr(github, 'open_issues', open_issues)
    return cfg, filed


def fake_claude(monkeypatch, lines, seen_cmds):
    async def run(cmd, **kw):
        seen_cmds.append(cmd)
        if kw.get('on_start'):
            kw['on_start'](SimpleNamespace(pid=0))
        for text in lines:  # each draft arrives in its own assistant message, as Claude finds it
            kw['on_line'](json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}))
        kw['on_line'](json.dumps({'type': 'result', 'subtype': 'success', 'result': '\n'.join(lines), 'is_error': False}))
        return SimpleNamespace(ok=True, returncode=0, output='')
    monkeypatch.setattr(runner, 'run', run)


class DraftHooks(Hooks):
    def __init__(self, cfg):
        super().__init__()
        self.cfg, self.drafts, self.lines = cfg, [], []
    def changed(self, job): job.save(self.cfg.jobs_dir)
    def log(self, job, line): self.lines.append(line)
    def draft(self, job): self.drafts.append(job)


def test_search_job_creates_drafts_only(env, monkeypatch):
    cfg, filed = env
    Job(problem='busy', stage=jobs.FIXING).save(cfg.jobs_dir)
    Job(problem='finished', stage=jobs.DONE).save(cfg.jobs_dir)
    cmds = []
    fake_claude(monkeypatch, [draft_line('aa'), draft_line('old', title='old: typo "a" should be "b"'),
                              draft_line('busy'), draft_line('finished'), draft_line('bb'), draft_line('cc'),
                              draft_line('dd')], cmds)
    hooks = DraftHooks(cfg)
    pl = pipeline.Pipeline(cfg, hooks)
    search = pl.create_search('typos please')
    assert search.kind == 'search' and search.stage == jobs.SEARCHING and search.problem.startswith('search-')
    made = asyncio.run(pl.run_search(search))
    assert [j.problem for j in made] == ['aa', 'finished', 'bb'] == [j.problem for j in hooks.drafts]  # max 3
    assert filed == []                                                       # nothing filed by a search
    on_disk = jobs.load_all(cfg.jobs_dir)
    assert on_disk['aa'].stage == jobs.DRAFT and on_disk['aa'].draft['search'] == search.problem
    assert on_disk['busy'].stage == jobs.FIXING and 'cc' not in on_disk
    assert search.stage == jobs.DONE and search.status == '3 draft(s)' and len(search.search['drafts']) == 3
    assert on_disk[search.problem].stage == jobs.DONE
    assert any(line.startswith('skipped (already filed)') for line in hooks.lines)
    prompt = cmds[0][cmds[0].index('-p') + 1]
    assert 'typos please' in prompt and 'old: typo "a" should be "b"' in prompt and 'busy' in prompt
    assert search.problem not in prompt.split('Skip these problems')[1].split('\n')[0]  # a search isn't a problem
    assert not pl.search_running(search)


def test_stopping_a_search_keeps_its_drafts(env, monkeypatch):
    cfg, filed = env
    pl = pipeline.Pipeline(cfg, DraftHooks(cfg))
    search = pl.create_search('anything')

    async def go():
        task = asyncio.create_task(pl.run_search(search))
        while not pl.search_running(search):
            await asyncio.sleep(0.01)
        await pl.stop_search(search)
        return await task

    async def run(cmd, **kw):
        proc = await asyncio.create_subprocess_exec('sleep', '30', start_new_session=True)
        kw['on_start'](proc)
        kw['on_line'](json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': draft_line('aa')}]}}))
        rc = await proc.wait()
        return SimpleNamespace(ok=False, returncode=rc, output='')
    monkeypatch.setattr(runner, 'run', run)
    made = asyncio.run(go())
    assert [j.problem for j in made] == ['aa'] and search.stage == jobs.DONE and 'stopped' in search.status


def test_failed_search_is_retried(env, monkeypatch):
    cfg, filed = env
    calls = []

    async def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(ok=False, returncode=1 if len(calls) == 1 else 0, output='boom')
    monkeypatch.setattr(runner, 'run', run)
    pl = pipeline.Pipeline(cfg, DraftHooks(cfg))
    search = pl.create_search('x')
    asyncio.run(pl.run_search(search))
    assert search.stage == jobs.FAILED and search.failed_stage == jobs.SEARCHING
    asyncio.run(pl.retry(search))
    assert search.stage == jobs.DONE and len(calls) == 2


def test_accept_files_once_then_starts_claude(env, monkeypatch):
    cfg, filed = env
    started = []

    async def start(self, job, auto_claude=False):
        started.append((job.problem, job.stage, auto_claude))
    monkeypatch.setattr(pipeline.Pipeline, 'start', start)
    job = Job(problem='aa', stage=jobs.DRAFT, draft={'title': 'aa: typo', 'description': 'x $y$', 'labels': ['statement']})
    pl = pipeline.Pipeline(cfg, Hooks())
    asyncio.run(pl.accept_draft(job))
    assert len(filed) == 1 and filed[0][1] == 'aa: typo' and '<span>$</span>y' in filed[0][2]
    assert job.issue_ref == (cfg.issue_repo, 900) and job.issue['number'] == 900
    assert started == [('aa', jobs.NEW, True)]
    asyncio.run(pl.accept_draft(job))  # no longer a draft: never files twice
    assert len(filed) == 1


def test_failed_filing_stays_draft(env, monkeypatch):
    cfg, filed = env

    async def broken(*a):
        raise RuntimeError('no network')
    monkeypatch.setattr(github, 'create_issue', broken)
    job = Job(problem='aa', stage=jobs.DRAFT, draft={'title': 'aa: typo', 'description': 'x', 'labels': ['statement']})
    hooks = Hooks()
    asyncio.run(pipeline.Pipeline(cfg, hooks).accept_draft(job))
    assert job.stage == jobs.DRAFT and job.issue_ref is None and 'no network' in hooks.notes[0]


# ---- the TUI asks first -------------------------------------------------------
def test_tui_files_only_after_confirmation(env, monkeypatch):
    cfg, filed = env
    from kfix.app import ConfirmModal, KfixApp
    accepted = []

    async def accept(self, job):
        accepted.append(job.problem)
    monkeypatch.setattr(pipeline.Pipeline, 'accept_draft', accept)
    Job(problem='aa', stage=jobs.DRAFT,
        draft={'title': 'aa: typo', 'description': 'x', 'labels': ['statement'], 'request': 'r'}).save(cfg.jobs_dir)

    async def go():
        app = KfixApp(cfg)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press('y')
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal) and 'aa: typo' in app.screen._text
            await pilot.press('n')
            await pilot.pause()
            assert accepted == []
            await pilot.press('y')
            await pilot.pause()
            await pilot.press('y')
            await pilot.pause(0.2)
            assert accepted == ['aa']
    asyncio.run(go())


def test_tui_search_is_a_job_that_i_stops(env, monkeypatch):
    cfg, filed = env
    from kfix.app import ConfirmModal, InputModal, KfixApp

    async def run(cmd, **kw):
        proc = await asyncio.create_subprocess_exec('sleep', '30', start_new_session=True)
        kw['on_start'](proc)
        kw['on_line'](json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': draft_line('aa')}]}}))
        rc = await proc.wait()
        return SimpleNamespace(ok=False, returncode=rc, output='')
    monkeypatch.setattr(runner, 'run', run)

    async def go():
        app = KfixApp(cfg)
        async with app.run_test() as pilot:
            await pilot.press('s')
            await pilot.pause()
            assert isinstance(app.screen, InputModal)
            await pilot.press(*'commas')
            await pilot.press('enter')
            for _ in range(50):
                await pilot.pause(0.05)
                if 'aa' in app.jobs:
                    break
            search = app.job
            assert search.kind == 'search' and search.stage == jobs.SEARCHING and app.jobs['aa'].stage == jobs.DRAFT
            await pilot.press('i')
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal) and 'commas' in app.screen._text
            await pilot.press('y')
            for _ in range(50):
                await pilot.pause(0.05)
                if search.stage == jobs.DONE:
                    break
            assert search.stage == jobs.DONE and 'stopped' in search.status and filed == []
    asyncio.run(go())
