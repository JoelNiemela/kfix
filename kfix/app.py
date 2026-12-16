"""The kfix TUI (Textual)."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import time
from collections import deque
from functools import partial

from rich.markdown import Markdown as RichMarkdown
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Header,
    Input,
    Label,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from . import chardiff, claude, commitmsg, jobs, lessons, review
from .config import Config
from . import github
from .github import parse_add_input
from .jobs import Job
from .joblist import JobList
from .pipeline import DiffInfo, Pipeline
from .verify import VerifyResult
from .verify import tag as verify_tag

SPINNER = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'

STAGE_STYLE = {
    jobs.NEW: 'yellow', jobs.CLONING: 'yellow', jobs.CLAUDE: 'yellow', jobs.COMMITTING: 'yellow',
    jobs.TESTING: 'yellow', jobs.PUSHING: 'yellow', jobs.FIXING: 'bold cyan', jobs.REVIEW: 'bold cyan',
    jobs.FAILED: 'bold red', jobs.DONE: 'green', jobs.ABANDONED: 'dim',
}


def _elapsed(since: float) -> str:
    s = int(time.time() - since)
    if s < 60:
        return f'{s}s'
    if s < 3600:
        return f'{s // 60}m{s % 60:02d}'
    return f'{s // 3600}h{(s % 3600) // 60:02d}'


class InputModal(ModalScreen[str | None]):
    DEFAULT_CSS = """
    InputModal { align: center middle; }
    InputModal > Vertical { width: 90; height: auto; border: thick $accent; background: $surface; padding: 1 2; }
    InputModal Label { width: 100%; }
    """
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]

    def __init__(self, title: str, placeholder: str = '', value: str = ''):
        super().__init__()
        self._title, self._placeholder, self._value = title, placeholder, value

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title)
            yield Input(value=self._value, placeholder=self._placeholder)
            yield Label('[dim]Enter to confirm, Esc to cancel[/dim]')

    @on(Input.Submitted)
    def _submit(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    DEFAULT_CSS = """
    ConfirmModal { align: center middle; }
    ConfirmModal > Vertical { width: 80; max-width: 95%; height: auto; border: thick $error; background: $surface; padding: 1 2; }
    ConfirmModal Label { width: 100%; }  /* a Label is as wide as its text by default: long messages were cut off */
    ConfirmModal #confirm-text { margin-bottom: 1; }
    """
    BINDINGS = [Binding('y', 'yes', 'Yes'), Binding('n,escape', 'no', 'No')]

    def __init__(self, text: str):
        super().__init__()
        self._text = text

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._text, id='confirm-text', markup=False)
            yield Label('[b]y[/b] = yes, [b]n[/b]/Esc = no')

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class _AppHooks:
    """Adapter so the pipeline's hook names don't clash with Textual's App attributes (e.g. App.log)."""

    def __init__(self, app: KfixApp):
        self.app = app

    def changed(self, job: Job) -> None:
        self.app.job_changed(job)

    def log(self, job: Job, line: str) -> None:
        self.app.job_log(job, line)

    def failed(self, job: Job) -> None:
        self.app.job_failed(job)

    def attention(self, job: Job, message: str) -> None:
        self.app.job_attention(job, message)


class KfixApp(App):
    TITLE = 'kfix'
    CSS = """
    #jobs { width: 46; border-right: solid $panel-lighten-2; }
    #detail { width: 1fr; }
    #diff-scroll { height: 1fr; }
    #commit-row { height: auto; padding: 0 1; }
    #commit-source { color: $text-muted; }
    #commit-msg { width: 1fr; }
    .pane-text { padding: 0 1; }
    #keys { dock: bottom; height: 1; background: $panel; color: $text-muted; padding: 0 1; }
    """
    BINDINGS = [
        Binding('a', 'add', 'Add'),
        Binding('c', 'claude', 'Claude'),
        Binding('C,shift+c', 'claude_interactive', 'Claude (interactive)'),
        Binding('i', 'interrupt', 'Interrupt Claude'),
        Binding('e', 'edit', 'Edit'),
        Binding('r', 'ready', 'Ready→review'),
        Binding('y', 'approve', 'Approve'),
        Binding('f', 'feedback', 'Feedback→Claude'),
        Binding('m', 'message', 'Commit msg'),
        Binding('o', 'open_render', 'Render+open'),
        Binding('z', 'toggle_focus', 'Diff focus'),
        Binding('x', 'discard', 'Discard'),
        Binding('R,shift+r', 'retry', 'Retry'),
        Binding('p', 'push_anyway', 'Push anyway'),
        Binding('d', 'drop', 'Drop'),
        Binding('q', 'quit', 'Quit'),
    ]

    def __init__(self, cfg: Config):
        super().__init__()
        self.cfg = cfg
        self.jobs: dict[str, Job] = {}
        self.busy: set[str] = set()
        self.logs: dict[str, deque[str]] = {}
        self.selected: str | None = None
        self.diffs: dict[str, DiffInfo] = {}
        self.focus_mode = True
        self.tick = 0
        self.pipeline = Pipeline(cfg, _AppHooks(self))
        # Caches so a job update only touches what changed. Rebuilding the Footer (refresh_bindings) or
        # re-parsing the Markdown costs tens of milliseconds each, and with dozens of jobs reporting
        # status that starved the event loop: a laggy UI, and clicks on Footer keys that had just been
        # removed crashed Textual.
        self._bindings_sig: tuple | None = None
        self._detail_cache: dict[str, object] = {}
        self._load_timer = None
        self._log_shown: str | None = None  # the job whose log the Log tab shows

    # ---- layout ------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield JobList(id='jobs')
            with TabbedContent(id='detail', initial='tab-diff'):
                with TabPane('Issue', id='tab-issue'):
                    with VerticalScroll():
                        yield Static(id='issue-md', classes='pane-text')
                with TabPane('Diff', id='tab-diff'):
                    with VerticalScroll(id='diff-scroll'):
                        yield Static(id='diff-view', classes='pane-text')
                    with Horizontal(id='commit-row'):
                        yield Label('', id='commit-source')
                        yield Input(id='commit-msg', placeholder='commit message')
                with TabPane('Tests', id='tab-tests'):
                    with VerticalScroll():
                        yield Static(id='tests-view', classes='pane-text')
                with TabPane('Error', id='tab-error'):
                    with VerticalScroll():
                        yield Static(id='error-view', classes='pane-text')
                with TabPane('Log', id='tab-log'):
                    yield RichLog(id='log-view', max_lines=5000, wrap=False, markup=False, highlight=False)
        # Not Textual's Footer: that rebuilds a widget per key on every binding change (tens of ms).
        yield Static(id='keys')

    def on_mount(self) -> None:
        self.jobs = jobs.load_all(self.cfg.jobs_dir)
        for job in self.jobs.values():
            if job.stage in jobs.RUNNING:  # kfix was restarted mid-stage
                job.failed_stage = job.stage
                job.stage = jobs.FAILED
                job.error = f'interrupted while {job.failed_stage} (kfix was restarted) — press R to retry'
                job.status = 'interrupted by restart'  # not the stale live status, e.g. "queued"
                job.save(self.cfg.jobs_dir)
        for job in self.jobs.values():
            if job.stage == jobs.NEW:
                self._spawn(job, self.pipeline.start(job))
        self.refresh_table()
        if self.jobs:
            self.select(next(iter(self.jobs)))
        self.set_interval(1.0, self._on_tick)
        self.set_interval(2.0, self._scan_new_jobs)
        self.run_worker(self._backfill_people, exclusive=False)
        self.sub_title = 'DRY RUN (KFIX_NO_PUSH)' if self.cfg.no_push else str(self.cfg.problems_dir)

    async def _backfill_people(self) -> None:
        """Jobs added by an older kfix have no author/assignees on their issue: look them up once."""
        for job in list(self.jobs.values()):
            issue = job.issue
            if not issue or 'assignees' in issue or job.stage in jobs.FINISHED:
                continue
            try:
                fresh = await github.fetch_issue(issue.get('repo') or self.cfg.issue_repo, int(issue['number']))
            except Exception:  # noqa: BLE001 — cosmetic; try again at the next start
                continue
            issue['author'], issue['assignees'] = fresh['author'], fresh['assignees']
            job.save(self.cfg.jobs_dir)
            if job.problem == self.selected:
                self.refresh_detail(job)

    def _sync_bindings(self) -> None:
        """Update the key bar when a key's availability changed (keys themselves obey check_action)."""
        shown = tuple(b for b in self.BINDINGS if b.show and self.check_action(b.action, ()))
        if shown != self._bindings_sig:
            self._bindings_sig = shown
            bar = Text()
            for b in shown:
                bar.append(f' {b.key.split(",")[0]} ', style='bold reverse')
                bar.append(f' {b.description}  ')
            for keys in self.query('#keys').results(Static):
                keys.update(bar)

    async def on_event(self, event: events.Event) -> None:
        try:
            await super().on_event(event)
        except AttributeError:
            # Textual bug: a mouse-down on a widget removed in the same frame (parent is None) raises
            # in Screen._forward_event and takes the whole app down. Drop that click instead.
            if not isinstance(event, events.MouseEvent):
                raise

    # ---- hooks for the pipeline ----------------------------------------
    def job_changed(self, job: Job) -> None:
        job.save(self.cfg.jobs_dir)
        self.refresh_table()
        if job.problem == self.selected:
            self.refresh_detail(job, stage_changed=True)
        self._sync_bindings()

    def job_log(self, job: Job, line: str) -> None:
        buf = self.logs.setdefault(job.problem, deque(maxlen=5000))
        stamped = f'{time.strftime("%H:%M:%S")} {line}'
        buf.append(stamped)
        if job.problem == self._log_shown:
            self.query_one('#log-view', RichLog).write(stamped)

    def job_failed(self, job: Job) -> None:
        self.bell()
        self.notify(f'{job.problem} failed at {job.failed_stage}', title='kfix', severity='error', timeout=15)

    def job_attention(self, job: Job, message: str) -> None:
        self.notify(message, title='kfix', timeout=8)

    # ---- job list ------------------------------------------------------
    def _spawn(self, job: Job, coro) -> None:
        self.busy.add(job.problem)

        async def wrapper():
            try:
                await coro
            except Exception as e:  # noqa: BLE001 — surface any bug as a job failure
                import traceback
                await self.pipeline._fail(job, job.stage, f'internal error: {e}\n{traceback.format_exc()}')
            finally:
                self.busy.discard(job.problem)
                self._sync_bindings()

        self.run_worker(wrapper, group=job.problem, exclusive=False)
        self._sync_bindings()

    def _row(self, job: Job) -> tuple:
        style = STAGE_STYLE.get(job.stage, '')
        if job.stage in jobs.RUNNING:
            icon = SPINNER[self.tick % len(SPINNER)]
        elif job.stage == jobs.FAILED:
            icon = '✗'
        elif job.stage == jobs.DONE:
            icon = '✓'
        elif job.stage in (jobs.FIXING, jobs.REVIEW):
            icon = '▶'
        else:
            icon = ' '
        stage = job.stage if job.stage != jobs.FAILED else f'failed@{job.failed_stage}'
        if job.status and job.stage != jobs.DONE:
            stage += f' ({job.status})'
        return (
            Text(job.problem, style='bold' if job.stage in jobs.WAITING_FOR_USER else ''),
            job.issue_label,
            Text(f'{icon} {stage}', style=style),
            _elapsed(job.stage_since),
        )

    def refresh_table(self) -> None:
        ordered = sorted(self.jobs.values(), key=lambda j: j.created)
        self.query_one('#jobs', JobList).set_rows([(job.problem, self._row(job)) for job in ordered])

    def _on_tick(self) -> None:
        self.tick += 1
        if any(j.stage in jobs.RUNNING or j.stage in jobs.WAITING_FOR_USER for j in self.jobs.values()):
            self.refresh_table()

    def _scan_new_jobs(self) -> None:
        for p in self.cfg.jobs_dir.glob('*.json'):
            name = p.stem
            if name in self.jobs:
                continue
            try:
                job = Job.load(p)
            except Exception:  # noqa: BLE001
                continue
            self.jobs[job.problem] = job
            self.refresh_table()
            if job.stage == jobs.NEW:
                self._spawn(job, self.pipeline.start(job))

    @on(JobList.Highlighted, '#jobs')
    def _row_highlighted(self, event: JobList.Highlighted) -> None:
        key = event.key
        if not event.job_list.is_attached:  # a late message while the app shuts down
            return
        if key != event.job_list.cursor_key:  # stale: the cursor has moved on since it was posted
            return
        if key and key != self.selected:
            self.select(key)

    def select(self, problem: str) -> None:
        """Move the selection at once; load the job's panes a moment later (behind a spinner), so
        moving through the list never waits for them and holding an arrow key skips the jobs in between."""
        self.selected = problem
        for job_list in self.query('#jobs').results(JobList):  # absent while the app shuts down
            job_list.move_to(problem)
        self._sync_bindings()
        for detail in self.query('#detail').results(TabbedContent):
            detail.loading = True
        if self._load_timer is not None:
            self._load_timer.stop()
        self._load_timer = self.set_timer(0.06, partial(self._load_selected, problem))

    LOG_REPLAY = 1000  # lines of a job's log shown on selecting it (the full log is in the logs dir)

    def _load_selected(self, problem: str) -> None:
        if problem != self.selected or problem not in self.jobs:
            return
        job = self.jobs[problem]
        log = self.query_one('#log-view', RichLog)
        log.clear()
        log.write(f'problem dir: {self.pipeline.dir(job)}')
        log.write(f'logs:        {self.cfg.logs_dir / problem}')
        log.write(f'state:       {job.path(self.cfg.jobs_dir)}')
        lines = list(self.logs.get(problem, ()))
        if len(lines) > self.LOG_REPLAY:
            log.write(f'… {len(lines) - self.LOG_REPLAY} earlier lines: see the logs dir')
        for line in lines[-self.LOG_REPLAY:]:
            log.write(line)
        self._log_shown = problem
        self.refresh_detail(job, stage_changed=True)
        self.query_one('#detail', TabbedContent).loading = False

    @property
    def job(self) -> Job | None:
        return self.jobs.get(self.selected) if self.selected else None

    # ---- detail panes ----------------------------------------------------
    def refresh_detail(self, job: Job, stage_changed: bool = False) -> None:
        issue = job.issue
        md = f'# {job.problem}\n\n'
        if issue:
            md += f'**[#{issue["number"]}]({issue["url"]})** {issue["title"]}  \n'
            md += f'labels: {", ".join(issue.get("labels", [])) or "-"} · state: {issue.get("state", "?")}  \n'
            if 'assignees' in issue:  # jobs added by an older kfix have no people recorded
                assigned = ', '.join(github.format_person(a) for a in issue['assignees']) or 'nobody'
                md += f'filed by: {github.format_person(issue.get("author"))} · assigned to: {assigned}'.replace('<', '&lt;')
            md += '\n\n---\n\n'
            md += (issue.get('body') or '*(no body)*')
        else:
            md += '*(no GitHub issue — added by problem id)*'
        self._update_if_changed('#issue-md', (job.problem, md), lambda w: w.update(RichMarkdown(md)))
        tests = self._tests_text(job)
        self._update_if_changed('#tests-view', (job.problem, tests.plain, tuple(map(str, tests.spans))),
                                lambda w: w.update(tests))
        err = Text()
        if job.error:
            err.append(f'failed at {job.failed_stage}\n\n', style='bold red')
            err.append(job.error + '\n\n')
            err.append(f'logs: {self.cfg.logs_dir / job.problem}\n', style='dim')
            err.append(f'error log: {self.cfg.error_log}\n', style='dim')
        else:
            err.append('no error', style='dim')
        self._update_if_changed('#error-view', (job.problem, err.plain), lambda w: w.update(err))
        if (self.pipeline.dir(job) / '.git').is_dir():
            if job.problem in self.diffs:  # show the last diff now; the worker updates it if it changed
                self._render_diff(job, self.diffs[job.problem])
            elif self._detail_cache.get('#diff-view', (None,))[0] != job.problem:
                self.query_one('#diff-scroll').loading = True
            self.run_worker(partial(self._refresh_diff, job), group=f'diff-{job.problem}', exclusive=True)
        else:
            self.query_one('#diff-scroll').loading = False
            self._update_if_changed('#diff-view', (job.problem, 'not cloned'),
                                    lambda w: w.update(Text('(not cloned yet)', style='dim')))
        if stage_changed:
            tabs = self.query_one('#detail', TabbedContent)
            if job.stage == jobs.FAILED:
                tabs.active = 'tab-error'
            elif job.stage == jobs.FIXING:
                tabs.active = 'tab-issue'
            elif job.stage == jobs.REVIEW:
                tabs.active = 'tab-diff'
            elif job.stage in (jobs.TESTING,):
                tabs.active = 'tab-log'

    def _update_if_changed(self, selector: str, key, update) -> None:
        if self._detail_cache.get(selector) != key:
            self._detail_cache[selector] = key
            update(self.query_one(selector))

    async def _refresh_diff(self, job: Job) -> None:
        # Shielded: if a newer refresh cancels this worker, the git commands still finish (and release
        # the index lock) instead of being orphaned mid-run.
        info = await asyncio.shield(self.pipeline.diff(job))
        self.diffs[job.problem] = info
        if job.problem != self.selected:
            return
        self._render_diff(job, info)
        self.query_one('#diff-scroll').loading = False

    def _render_diff(self, job: Job, info: DiffInfo) -> None:
        self._update_if_changed('#diff-view', (job.problem, info.digest, self.focus_mode),
                                lambda view: self._render_diff_view(view, info))
        msg, source = commitmsg.choose(job.commit_msg_user, info.files, job.claude_result,
                                       job.issue['title'] if job.issue else None, job.problem)
        inp = self.query_one('#commit-msg', Input)
        if not inp.has_focus and inp.value != msg:
            inp.value = msg
        if job.stack_commit:
            source += ', new commit on top of the fix'
        self._update_if_changed('#commit-source', source, lambda w: w.update(f'msg ({source}): '))

    def _render_diff_view(self, view: Static, info: DiffInfo) -> None:
        def section(part: DiffInfo, title: str) -> Text:
            st = chardiff.stats(part.files)
            out = Text()
            out.append(f'{title} · {st["files"]} file(s), {st["changed"]} changed, '
                       f'{st["added"]} added, {st["removed"]} removed line(s) · focus {"on" if self.focus_mode else "off"} (z)\n\n',
                       style='dim')
            out.append_text(chardiff.render_rich(part.files, self.focus_mode, self.cfg.focus_context))
            return out

        committed = info.committed if info.committed and info.committed.text.strip() else None
        if committed is None:
            if not info.text.strip():
                view.update(Text('(no changes)', style='dim'))
            else:
                view.update(section(info, f'vs {info.base[:10]}'))
            return
        # A new commit will be stacked on the earlier fix commit: show both, newest first.
        # (styles only on the spans: a Text's own style= is the base style of everything appended to it)
        out = Text()
        out.append('NEW COMMIT (not committed yet)\n', style='bold yellow')
        out.append_text(section(info, 'vs HEAD') if info.text.strip() else Text('(no changes yet)\n', style='dim'))
        out.append('\n\nEARLIER COMMIT(S) OF THIS FIX\n', style='bold')
        out.append_text(section(committed, f'{committed.base[:10]}..HEAD'))
        view.update(out)

    def _tests_text(self, job: Job) -> Text:
        t = Text()
        if not job.tests:
            t.append('no test results yet', style='dim')
            return t
        if rv := job.review:
            ok = not review.blocking(rv)
            stale = '' if rv.get('sha') == job.commit_sha else f' (of an earlier commit {(rv.get("sha") or "")[:10]})'
            t.append(('✓ ' if ok else '✗ ') + review.describe(rv).split('\n', 1)[0] + stale + '\n',
                     style='bold green' if ok else 'bold red')
            body = review.describe(rv).split('\n', 1)[1:]
            if body:
                t.append(''.join('  ' + ln + '\n' for ln in body[0].splitlines()))
            t.append('\n')
        for name, d in job.tests.items():
            vr = VerifyResult.from_dict(d)
            t.append(('✓ ' if vr.passed else '✗ ') + vr.summary() + '\n', style='bold green' if vr.passed else 'bold red')
            if vr.missing_toolchains:
                t.append(f'  missing toolchain(s): {", ".join(vr.missing_toolchains)} — run `kfix doctor`\n', style='yellow')
            for i, e in enumerate(vr.errors):
                tag = ''
                if vr.preexisting is not None and i < len(vr.preexisting):
                    tag = verify_tag(vr.preexisting[i])
                t.append(f'  {tag}{e}\n', style='red')
            if vr.note:
                t.append(f'  {vr.note}\n', style='dim')
            if vr.table:
                t.append(vr.table + '\n')
            t.append('\n')
        return t

    # ---- actions -------------------------------------------------------
    def check_action(self, action: str, parameters) -> bool | None:
        always = {'add', 'quit', 'toggle_focus', 'command_palette'}
        if action in always or action.startswith(('focus', 'scroll', 'select', 'cursor')):
            return True
        job = self.job
        if job is None:
            return None if action in {b.action for b in self.BINDINGS} else True
        busy = job.problem in self.busy
        fixable = job.stage in (jobs.FIXING, jobs.REVIEW) or (
            job.stage == jobs.FAILED and job.failed_stage in (jobs.CLAUDE, jobs.TESTING, jobs.COMMITTING, jobs.REVIEW, jobs.PUSHING))
        cloned = (self.pipeline.dir(job) / '.git').is_dir()
        rules = {
            'claude': fixable and not busy,
            'claude_interactive': fixable and not busy,
            'interrupt': self.pipeline.claude_running(job),
            'edit': fixable and not busy,
            'ready': job.stage in (jobs.FIXING, jobs.FAILED) and fixable and not busy,
            'approve': job.stage == jobs.REVIEW and not busy,
            'message': job.stage == jobs.REVIEW,
            'feedback': fixable and not busy,
            'open_render': cloned and not busy,
            'discard': fixable and not busy and cloned,
            'retry': job.stage == jobs.FAILED and not busy,
            'push_anyway': not busy and bool(self.pipeline.override_summary(job)),
            'drop': not busy,
        }
        if action in rules:
            return True if rules[action] else None
        return True

    def _need_job(self) -> Job | None:
        job = self.job
        if job is None:
            self.notify('no job selected', severity='warning')
        return job

    def action_add(self) -> None:
        def done(value: str | None) -> None:
            if not value or not value.strip():
                return
            for target, override in parse_add_input(value):
                self.run_worker(partial(self._add, target, override), exclusive=False)

        self.push_screen(InputModal('Add: issue numbers / URLs / problem ids (space separated), or "<issue> <problemid>"',
                                    '355 349 xorsist'), done)

    async def _add(self, target: str, override: str | None) -> None:
        try:
            job = await self.pipeline.create_job(target, override, self.jobs)
        except Exception as e:  # noqa: BLE001
            self.notify(str(e), title=f'add {target}', severity='error', timeout=12)
            return
        self.jobs[job.problem] = job
        self.refresh_table()
        self.select(job.problem)
        self._spawn(job, self.pipeline.start(job))

    def action_claude(self) -> None:
        if job := self._need_job():
            self._spawn(job, self.pipeline.run_claude(job))

    def action_feedback(self) -> None:
        job = self._need_job()
        if not job:
            return

        def done(text: str | None) -> None:
            if text and text.strip():
                self._spawn(job, self.pipeline.run_claude(job, feedback=text.strip()))

        hint = 'continues the previous Claude session' if job.claude_session else 'starts a new Claude session'
        self.push_screen(InputModal(f'Feedback for Claude on {job.problem} ({hint})'), done)

    async def _foreground(self, job: Job, argv: list[str]) -> None:
        """Suspend the TUI, run an interactive program in the problem dir, then check for changes."""
        self.busy.add(job.problem)
        try:
            with self.suspend():
                # Other jobs keep running while the program has the terminal, so the app keeps trying to
                # draw. Textual has stopped its output thread during a suspend and queues those writes in a
                # small bounded queue: after ~30 of them the event loop blocks for good and kfix never comes
                # back. So throw the writes away until the program exits; the screen is repainted below.
                driver = self._driver
                if driver is not None:
                    driver.write = lambda data: None  # shadows the method on this instance only
                try:
                    proc = await asyncio.create_subprocess_exec(*argv, cwd=self.pipeline.dir(job))
                    await proc.wait()
                finally:
                    if driver is not None:
                        del driver.write
            self.refresh(repaint=True, layout=True)
            if self.screen is not None:
                self.screen.refresh(repaint=True, layout=True)
            if job.stage == jobs.FAILED:
                job.set_stage(jobs.FIXING)
            if not await self.pipeline.ready(job):
                self.job_changed(job)
                self.notify(f'{job.problem}: no changes', severity='warning')
        finally:
            self.busy.discard(job.problem)
            self._sync_bindings()

    async def action_claude_interactive(self) -> None:
        if job := self._need_job():
            render = self.cfg.render_dir / job.problem / 'claude'
            render.mkdir(parents=True, exist_ok=True)
            lf = self.cfg.lessons_file
            prompt = claude.build_prompt(job.problem, self.pipeline.dir(job), job.issue, render,
                                         lessons.read(lf), lf, interactive=True)
            await self._foreground(job, claude.interactive_cmd(prompt, render, self.cfg.claude_model, lf.parent))

    async def action_edit(self) -> None:
        if job := self._need_job():
            d = self.pipeline.dir(job)
            files = sorted((d / 'problem_statement').glob('problem*.tex')) or [d]
            editor = os.environ.get('VISUAL') or os.environ.get('EDITOR') or 'vi'
            await self._foreground(job, [*shlex.split(editor), *map(str, files)])

    async def action_ready(self) -> None:
        if job := self._need_job():
            if job.stage == jobs.FAILED:
                job.set_stage(jobs.FIXING)
            if not await self.pipeline.ready(job):
                self.job_changed(job)
                self.notify(f'{job.problem}: nothing to review (no changes)', severity='warning')

    def action_message(self) -> None:
        self.query_one('#detail', TabbedContent).active = 'tab-diff'
        self.query_one('#commit-msg', Input).focus()

    @on(Input.Submitted, '#commit-msg')
    def _msg_submitted(self, event: Input.Submitted) -> None:
        if job := self.job:
            job.commit_msg_user = event.value.strip() or None
            job.save(self.cfg.jobs_dir)
            self._refresh_label_after_edit(job)
        self.query_one('#jobs', JobList).focus()

    def _refresh_label_after_edit(self, job: Job) -> None:
        if info := self.diffs.get(job.problem):
            self._render_diff(job, info)

    def on_key(self, event) -> None:
        if event.key == 'escape' and self.query_one('#commit-msg', Input).has_focus:
            self.query_one('#jobs', JobList).focus()
            event.stop()

    async def action_approve(self) -> None:
        job = self._need_job()
        if not job:
            return
        shown = self.diffs.get(job.problem)
        current = await self.pipeline.diff(job)
        if shown is None or shown.digest != current.digest:
            self.diffs[job.problem] = current
            self._render_diff(job, current)
            self.notify('The diff changed since it was shown — review it again, then press y', severity='warning')
            return
        if not current.text.strip() and not job.commit_sha:
            self.notify('nothing to commit', severity='warning')
            return
        message = self.query_one('#commit-msg', Input).value.strip()
        self._spawn(job, self.pipeline.approve(job, message))

    async def _browser(self) -> list[str]:
        """The `browser` config value, else the system's default web browser; [] if neither is usable."""
        if self.cfg.browser:
            return shlex.split(self.cfg.browser)
        try:
            proc = await asyncio.create_subprocess_exec('xdg-settings', 'get', 'default-web-browser',
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await proc.communicate()
        except OSError:
            return []
        name = out.decode().strip().removesuffix('.desktop')
        return [name] if name and shutil.which(name) else []

    def action_open_render(self) -> None:
        job = self._need_job()
        if not job:
            return

        async def go():
            self.notify(f'rendering {job.problem}…', timeout=4)
            paths = await self.pipeline.render(job)
            if not paths:
                self.notify('rendering failed — see Log', severity='error')
                return
            # One browser for both the HTML and the PDF (xdg-open would send the PDF to the PDF handler,
            # which may be a different browser).
            browser = await self._browser()
            cmds = [[*browser, *map(str, paths)]] if browser else [['xdg-open', str(p)] for p in paths]
            for cmd in cmds:
                await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.DEVNULL, start_new_session=True)

        self.run_worker(go, exclusive=False)

    def action_toggle_focus(self) -> None:
        self.focus_mode = not self.focus_mode
        if (job := self.job) and (info := self.diffs.get(job.problem)):
            self._render_diff(job, info)

    def action_discard(self) -> None:
        job = self._need_job()
        if not job:
            return

        def done(yes: bool | None) -> None:
            if yes:
                self._spawn(job, self.pipeline.discard(job))

        self.push_screen(ConfirmModal(f'Discard ALL local changes in {self.pipeline.dir(job)}'
                                      f' (git reset --hard {(job.base_sha or "HEAD")[:10]} + git clean -fd)?'), done)

    def action_interrupt(self) -> None:
        job = self._need_job()
        if not job or not self.pipeline.claude_running(job):
            return

        def done(yes: bool | None) -> None:
            if yes:
                self.run_worker(self.pipeline.interrupt_claude(job), exclusive=False)

        self.push_screen(ConfirmModal(f'Interrupt Claude on {job.problem}? What it has changed so far is kept for '
                                      'review, and f resumes its session.'), done)

    def action_retry(self) -> None:
        if job := self._need_job():
            self._spawn(job, self.pipeline.retry(job))

    def action_push_anyway(self) -> None:
        job = self._need_job()
        if not job:
            return
        ignored = self.pipeline.override_summary(job)
        if not ignored:
            self.notify('only possible when the tests failed with only [pre-existing] errors, or the review objected',
                        severity='warning')
            return

        masked = self.pipeline.masked_errors(job)

        def push() -> None:
            self._spawn(job, self.pipeline.push_ignoring_preexisting(job))

        def confirm_masked(yes: bool | None) -> None:
            if yes:
                push()

        def done(yes: bool | None) -> None:
            if not yes:
                return
            if not masked:
                return push()
            shown = masked[:8] + ([f'… and {len(masked) - 8} more'] if len(masked) > 8 else [])
            self.push_screen(ConfirmModal(
                f'{len(masked)} of these error(s) are MASKED, only POSSIBLY pre-existing: on origin/{self.cfg.branch} '
                'another error of the same file (or a broken grader/validator) stopped verifyproblem before it got '
                'there, so kfix cannot tell whether the fix caused them:\n\n' + '\n'.join(f'• {m}' for m in shown)
                + '\n\nCheck them yourself. Push anyway?'), confirm_masked)

        self.push_screen(ConfirmModal(
            f'Push {job.problem} anyway, ignoring {ignored}? (Test errors are counted per verifier; pre-existing '
            f'ones are also on origin/{self.cfg.branch}, and no error is new.)'
            + (f' The changes made since the tested commit {job.commit_sha[:10]} (Claude\'s attempt at the errors)'
               ' are discarded first.' if job.stage == jobs.REVIEW else '')
            + (f' The issue will be labelled "{self.cfg.pushed_label}".' if job.issue and self.cfg.pushed_label else '')), done)

    def action_drop(self) -> None:
        job = self._need_job()
        if not job:
            return

        def done(yes: bool | None) -> None:
            if not yes:
                return
            # Keep the cursor where it was: on the job that moves up into the dropped row (or the new last one).
            order = [j.problem for j in sorted(self.jobs.values(), key=lambda j: j.created)]
            at = order.index(job.problem)
            order.remove(job.problem)
            job.path(self.cfg.jobs_dir).unlink(missing_ok=True)
            del self.jobs[job.problem]
            self.selected = order[min(at, len(order) - 1)] if order else None
            self.refresh_table()
            if self.selected:
                self.select(self.selected)
            self._sync_bindings()

        if job.stage in jobs.FINISHED:
            done(True)
        else:
            self.push_screen(ConfirmModal(f'Drop {job.problem} from kfix? (the clone in {self.pipeline.dir(job)} is kept)'), done)


def run(cfg: Config) -> None:
    app = KfixApp(cfg)
    app.run()
    if (exc := getattr(app, '_exception', None)) is not None:
        # Textual prints the traceback to the terminal only; keep a copy that survives the scrollback.
        import traceback
        try:
            with open(cfg.error_log, 'a', encoding='utf-8') as f:
                f.write(f'[{time.strftime("%F %T")}] kfix crashed:\n'
                        + ''.join(traceback.format_exception(exc)) + '\n')
        except OSError:
            pass
