"""The per-problem pipeline. UI-agnostic: the TUI supplies `Hooks`."""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import itertools
import json
import shutil
import time
from pathlib import Path
from typing import Protocol

from . import chardiff, claude, commitmsg, drafts, github, jobs, lessons, review, runner
from .config import Config
from .jobs import Job
from .verify import VerifyResult, normalize_error, parse_output


# verifyproblem is Python: unbuffered, its lines arrive (and are timestamped in the logs) as they happen
UNBUFFERED = {'PYTHONUNBUFFERED': '1'}


class Slots:
    """A semaphore that serves waiters by priority (lowest first), FIFO among equals."""

    def __init__(self, n: int):
        self.free = n
        self._waiters: list[tuple] = []  # heap of (priority, seq, future)
        self._seq = 0

    def __call__(self, priority):
        return _SlotsCtx(self, priority)

    async def acquire(self, priority) -> None:
        if self.free > 0 and not self._waiters:
            self.free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (priority, self._seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()  # the slot was handed to us just as we were cancelled
            else:
                self._waiters = [w for w in self._waiters if w[2] is not fut]
                heapq.heapify(self._waiters)
            raise

    def release(self) -> None:
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)  # the slot passes straight to the waiter
                return
        self.free += 1


class _SlotsCtx:
    def __init__(self, slots: Slots, priority):
        self.slots, self.priority = slots, priority

    async def __aenter__(self):
        await self.slots.acquire(self.priority)

    async def __aexit__(self, *exc):
        self.slots.release()


class Hooks(Protocol):
    def changed(self, job: Job) -> None: ...
    def log(self, job: Job, line: str) -> None: ...
    def failed(self, job: Job) -> None: ...
    def attention(self, job: Job, message: str) -> None: ...


class DiffInfo:
    def __init__(self, text: str, files: list[chardiff.FileDiff], base: str):
        self.text = text
        self.files = files
        self.base = base
        self.digest = hashlib.sha1(text.encode()).hexdigest()


class Pipeline:
    def __init__(self, cfg: Config, hooks: Hooks):
        self.cfg = cfg
        self.hooks = hooks
        self.claude_sem = asyncio.Semaphore(cfg.claude_concurrency)
        # Verifier runs (baselines included) share test_concurrency slots. The problem that started testing
        # first goes first, so its baseline checks don't queue behind every later problem's verifiers.
        self.test_slots = Slots(cfg.test_concurrency)
        self._test_ticket = itertools.count()
        self.review_sem = asyncio.Semaphore(cfg.review_concurrency)
        self._search_procs: dict[str, asyncio.subprocess.Process] = {}
        self._stopped_searches: set[str] = set()
        self._git_locks: dict[str, asyncio.Lock] = {}
        self._claude_procs: dict[str, asyncio.subprocess.Process] = {}
        self._interrupted: set[str] = set()

    def git_lock(self, job: Job) -> asyncio.Lock:
        """Serializes index-writing git commands per problem (diff refresh vs. commit/discard/pull)."""
        return self._git_locks.setdefault(job.problem, asyncio.Lock())

    # ---- helpers -----------------------------------------------------
    def dir(self, job: Job) -> Path:
        return self.cfg.problems_dir / job.problem

    def log_file(self, job: Job, name: str) -> Path:
        d = self.cfg.logs_dir / job.problem
        d.mkdir(parents=True, exist_ok=True)
        return d / f'{name}.log'

    def _log(self, job: Job):
        return lambda line: self.hooks.log(job, line)

    def _set(self, job: Job, stage: str, status: str = '') -> None:
        job.set_stage(stage, status)
        self.hooks.changed(job)

    def _status(self, job: Job, status: str) -> None:
        job.status = status
        self.hooks.changed(job)

    async def _fail(self, job: Job, stage: str, message: str) -> None:
        job.stage = jobs.FAILED
        job.stage_since = time.time()
        job.failed_stage = stage
        job.error = message
        job.status = ''
        self.hooks.log(job, f'FAILED at {stage}: {message}')
        self.hooks.changed(job)
        first = message.strip().splitlines()[0] if message.strip() else '(no message)'
        try:
            with open(self.cfg.error_log, 'a', encoding='utf-8') as f:
                f.write(f'[{time.strftime("%F %T")}] {job.problem} {job.issue_label} failed at {stage}: {first}\n'
                        f'    logs: {self.cfg.logs_dir / job.problem}\n')
        except OSError:
            pass
        if shutil.which('notify-send'):
            try:
                proc = await asyncio.create_subprocess_exec(
                    'notify-send', '-u', 'critical', '-a', 'kfix', f'kfix: {job.problem} failed at {stage}', first[:200],
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await proc.wait()
            except OSError:
                pass
        self.hooks.failed(job)

    async def _head(self, job: Job) -> str | None:
        r = await runner.capture(['git', 'rev-parse', 'HEAD'], cwd=self.dir(job))
        return r.output.strip() if r.ok else None

    async def dirty(self, job: Job) -> bool:
        r = await runner.capture(['git', '--no-optional-locks', 'status', '--porcelain'], cwd=self.dir(job))
        return bool(r.output.strip())

    async def has_fix(self, job: Job) -> bool:
        """Working-tree changes, or our own unpushed commit (re-review after failed tests)."""
        if await self.dirty(job):
            return True
        return bool(job.commit_sha and not job.pushed and await self._head(job) == job.commit_sha)

    # ---- creating jobs ---------------------------------------------------
    async def issue_for_problem(self, problem: str) -> dict | None:
        """The open issue for a problem added by id; None if there is none.

        The issue list is fetched once and shared by adds made within a minute of each other."""
        task, when = getattr(self, '_open_issues', (None, 0.0))
        if task is None or time.time() - when > 60 or (task.done() and (task.cancelled() or task.exception())):
            task = asyncio.ensure_future(github.open_issues(self.cfg.issue_repo))
            self._open_issues = (task, time.time())
        found = github.issues_for_problem(await asyncio.shield(task), problem)
        if len(found) > 1:
            listing = '; '.join(f'#{i["number"]} {i["title"]}' for i in found)
            raise ValueError(f'{problem} has {len(found)} open issues, add the one to fix by number: {listing}')
        return await github.add_people(found[0]) if found else None

    async def create_job(self, target: str, problem_override: str | None, existing: dict[str, Job]) -> Job:
        kind, value, repo = github.parse_target(target, self.cfg.issue_repo)
        issue = None
        if kind == 'issue':
            issue = await github.fetch_issue(repo, int(value))
            problem = problem_override or github.problem_id_from_title(issue['title'])
            if not problem:
                raise ValueError(f'cannot tell the problem id from issue title {issue["title"]!r}; '
                                 f'add it as "{target} <problemid>"')
        else:
            problem = str(value)
            issue = await self.issue_for_problem(problem)
        old = existing.get(problem)
        if old and old.stage not in jobs.FINISHED:
            raise ValueError(f'{problem} is already in the pipeline (stage {old.stage})')
        job = Job(problem=problem, target=target, issue=issue)
        job.save(self.cfg.jobs_dir)
        return job

    # ---- draft issues ------------------------------------------------
    def create_search(self, request: str) -> Job:
        """A search is a job of its own (kind 'search'): its row shows progress, its Log tab the output."""
        key = f'search-{time.strftime("%Y%m%d-%H%M%S")}'
        n = 1
        while (self.cfg.jobs_dir / f'{key}.json').exists():
            n += 1
            key = f'search-{time.strftime("%Y%m%d-%H%M%S")}-{n}'
        job = Job(problem=key, kind='search', target=request, stage=jobs.SEARCHING, status='queued',
                  search={'request': request, 'drafts': []})
        job.save(self.cfg.jobs_dir)
        return job

    def search_running(self, job: Job) -> bool:
        return job.problem in self._search_procs

    async def run_search(self, job: Job) -> list[Job]:
        """Headless Claude searches for issues; each verified finding becomes a job in the DRAFT stage as soon
        as Claude reports it (hooks.draft). Files nothing on GitHub (see accept_draft)."""
        log = self._log(job)
        request = job.search['request']
        job.search['drafts'] = []
        self._set(job, jobs.SEARCHING, 'starting')
        existing = jobs.load_all(self.cfg.jobs_dir)
        try:
            open_issues = await github.open_issues(self.cfg.issue_repo)
        except Exception as e:  # noqa: BLE001 — still search; exact-title duplicates are then not caught here
            log(f'could not list open issues ({e}); searching anyway')
            open_issues = []
        open_titles = {i['title'] for i in open_issues}
        busy = sorted(p for p, j in existing.items() if j.stage not in jobs.FINISHED and j.kind != 'search')
        prompt = drafts.build_prompt(request, self.cfg.search_max_drafts, sorted(open_titles), busy)
        made: list[Job] = []
        seen: set[str] = set()
        on_draft = getattr(self.hooks, 'draft', None)

        def take(text: str) -> None:
            for d in drafts.parse(text):
                if d['title'] in seen or len(made) >= self.cfg.search_max_drafts:
                    continue
                seen.add(d['title'])
                if d['title'] in open_titles:
                    log(f'skipped (already filed): {d["title"]}')
                    continue
                current = jobs.load_all(self.cfg.jobs_dir).get(d['problem'])
                if current and current.stage not in jobs.FINISHED:
                    log(f'skipped ({d["problem"]} already has a job, stage {current.stage}): {d["title"]}')
                    continue
                draft = Job(problem=d['problem'], target=f'draft: {request}', stage=jobs.DRAFT,
                            draft={**d, 'request': request, 'search': job.problem})
                draft.save(self.cfg.jobs_dir)
                made.append(draft)
                job.search['drafts'].append(d['title'])
                log(f'DRAFT {d["title"]}')
                self._status(job, f'{len(made)} draft(s)')
                if on_draft:
                    on_draft(draft)

        def line(raw: str) -> None:
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                log(raw)
                return
            text, facts = claude.describe_event(ev)
            if text:
                for t in text.splitlines():
                    log(t)
            if ev.get('type') == 'assistant':
                for block in ev.get('message', {}).get('content', []):
                    if block.get('type') == 'text':
                        take(block.get('text', ''))
            elif ev.get('type') == 'result':
                take(ev.get('result') or '')
                job.search['result'] = ev.get('result')

        def started(proc) -> None:
            self._search_procs[job.problem] = proc
            self._status(job, 'searching')

        try:
            res = await runner.run(drafts.cmd(prompt, self.cfg.search_model), cwd=self.cfg.problems_dir,
                                   log_file=self.log_file(job, 'search'), on_line=line, on_start=started)
        except asyncio.CancelledError:
            if proc := self._search_procs.get(job.problem):
                await runner.terminate_group(proc)
            raise
        finally:
            self._search_procs.pop(job.problem, None)
        stopped = job.problem in self._stopped_searches
        self._stopped_searches.discard(job.problem)
        summary = f'{len(made)} draft(s)'
        if stopped:
            self._set(job, jobs.DONE, f'{summary}, stopped')
        elif res.returncode != 0:
            await self._fail(job, jobs.SEARCHING, f'the search exited {res.returncode} after {summary}:\n'
                                                  f'{(job.search.get("result") or res.output[-2000:])}')
        else:
            self._set(job, jobs.DONE, summary)
        self.hooks.attention(job, f'search finished: {summary}' + (' (stopped)' if stopped else ''))
        return made

    async def stop_search(self, job: Job) -> None:
        if proc := self._search_procs.get(job.problem):
            self._stopped_searches.add(job.problem)
            self._log(job)('stopping the search (at your request); the drafts found so far are kept')
            await runner.terminate_group(proc)

    def update_draft(self, job: Job, text: str) -> None:
        """Replace the draft's title/description/labels with an edited version (drafts.to_text format)."""
        if job.stage != jobs.DRAFT or not job.draft:
            raise ValueError(f'{job.problem} is not a draft')
        job.draft.update(drafts.from_text(text, job.problem))
        self.hooks.changed(job)

    async def accept_draft(self, job: Job) -> None:
        """The user accepted the draft AND confirmed filing it: file the issue, then work on it as usual
        (clone → headless Claude). Never called without that confirmation."""
        if job.stage != jobs.DRAFT or not job.draft:
            return
        d = job.draft
        repo = self.cfg.issue_repo
        self._log(job)(f'filing the accepted draft to {repo}: {d["title"]}')
        try:
            url, number = await github.create_issue(repo, d['title'], drafts.issue_body(d['description']), d['labels'])
        except Exception as e:  # noqa: BLE001
            job.status = 'filing failed'
            self.hooks.changed(job)
            self.hooks.attention(job, f'{job.problem}: filing the issue failed: {e}')
            self._log(job)(f'filing failed: {e}')
            return
        d['url'] = url
        job.issue_ref = (repo, number)
        job.target = url
        self._log(job)(f'filed {url}')
        try:
            job.issue = await github.fetch_issue(repo, number)
        except Exception:  # noqa: BLE001 — filed; start() retries the fetch
            job.issue = None
        self._set(job, jobs.NEW, 'filed')
        await self.start(job, auto_claude=True)

    # ---- stages ------------------------------------------------------
    async def start(self, job: Job, auto_claude: bool = False) -> None:
        """new → (fetch issue) → cloning → fixing (→ headless Claude, with auto_claude)"""
        log = self._log(job)
        if job.issue is None and job.issue_ref:
            try:
                job.issue = await github.fetch_issue(job.issue_ref[0], int(job.issue_ref[1]))
            except Exception as e:  # noqa: BLE001
                return await self._fail(job, jobs.NEW, str(e))
        self._set(job, jobs.CLONING)
        d = self.dir(job)
        lf = self.log_file(job, 'clone')
        if (d / '.git').is_dir() and [p.name for p in d.iterdir()] == ['.git'] and await self._head(job) is None:
            # A clone that was killed half-way (e.g. kfix exited): nothing checked out and no commit.
            # There is nothing of the user's in it, so start over.
            log(f'{d} is an unfinished clone (no commit, no files): removing it and cloning again')
            shutil.rmtree(d)
        if (d / '.git').is_dir():
            r = await runner.capture(['git', 'remote', 'get-url', 'origin'], cwd=d)
            if f'{self.cfg.org}/{job.problem}' not in r.output:
                return await self._fail(job, jobs.CLONING, f'{d} exists but its origin is {r.output.strip()!r}')
            r = await runner.capture(['git', 'branch', '--show-current'], cwd=d)
            if r.output.strip() != self.cfg.branch:
                return await self._fail(job, jobs.CLONING, f'{d} is on branch {r.output.strip()!r}, not {self.cfg.branch}')
            if await self.dirty(job):
                log('existing clone has uncommitted changes — keeping them, not pulling')
                job.status = 'kept local changes'
            else:
                async with self.git_lock(job):
                    r = await runner.git(['pull', '--ff-only'], cwd=d, log_file=lf, on_line=log)
                if not r.ok:
                    return await self._fail(job, jobs.CLONING, f'git pull --ff-only failed:\n{r.output}')
        elif d.exists():
            return await self._fail(job, jobs.CLONING, f'{d} exists but is not a git repository')
        else:
            url = f'git@github.com:{self.cfg.org}/{job.problem}.git'
            r = await runner.git(['clone', url, str(d)], cwd=self.cfg.problems_dir, log_file=lf, on_line=log)
            if not r.ok:
                if 'Repository not found' in r.output:
                    return await self._fail(
                        job, jobs.CLONING,
                        f'{self.cfg.org}/{job.problem} does not exist (or you have no access): this problem has no '
                        f'repository yet, so it cannot be fixed through kfix (cf. the "missing repository" label).\n\n{r.output}')
                return await self._fail(job, jobs.CLONING, f'git clone {url} failed:\n{r.output}')
        await runner.git(['fetch', 'origin'], cwd=d, log_file=lf, on_line=log)
        head = await self._head(job)
        r = await runner.capture(['git', 'merge-base', 'HEAD', f'origin/{self.cfg.branch}'], cwd=d)
        job.base_sha = r.output.strip() if r.ok and r.output.strip() else head
        if head and head != job.base_sha:
            # Unpushed local commit(s) on top of origin: part of the fix, shown in the review and
            # pushed on approval (the last one is amended with the approved message).
            job.commit_sha, job.pushed = head, False
            log(f'clone has unpushed local commit(s) {job.base_sha[:10]}..{head[:10]} — included in the review')
        status = job.status
        self._set(job, jobs.FIXING, status)
        if await self.has_fix(job):
            await self.ready(job)
        elif auto_claude:
            await self.run_claude(job)
        else:
            self.hooks.attention(job, f'{job.problem}: cloned — press c (Claude), C (interactive) or e (edit)')

    async def run_claude(self, job: Job, feedback: str | None = None, test_errors: tuple[str, str] | None = None) -> None:
        """Headless Claude: the first fix, feedback on it (resumed), or with test_errors = (errors for
        Claude, the TESTING failure message) its one attempt at the errors of a failed test run."""
        log = self._log(job)
        self._interrupted.discard(job.problem)
        self._set(job, jobs.CLAUDE, 'queued' if not test_errors else 'queued (fixing test errors)')
        known_lessons = lessons.read(self.cfg.lessons_file)
        async with self.claude_sem:
            if job.problem in self._interrupted:  # interrupted while queued: never started
                return await self._after_interrupt(job, test_errors, None)
            self._status(job, 'running' if not test_errors else 'fixing test errors')
            render = self.cfg.render_dir / job.problem / 'claude'
            render.mkdir(parents=True, exist_ok=True)
            if test_errors:
                # Its changes become a commit of their own unless its reply says AMEND (also if interrupted).
                job.stack_commit, job.commit_msg_user = True, None
                resumed = bool(job.claude_session)
                prompt = claude.build_test_fix_prompt(self.dir(job), test_errors[0], resumed,
                                                      '' if resumed else known_lessons)
                cmd = claude.headless_cmd(prompt, render, resume=job.claude_session, model=self.cfg.claude_model)
            elif feedback and job.claude_session:
                cmd = claude.headless_cmd(feedback, render, resume=job.claude_session, model=self.cfg.claude_model)
            else:
                prompt = claude.build_prompt(job.problem, self.dir(job), job.issue, render, known_lessons)
                if feedback:
                    prompt += f'\n\nAdditional instructions from the user:\n{feedback}\n'
                cmd = claude.headless_cmd(prompt, render, model=self.cfg.claude_model)
            facts: dict = {}
            raw_lf = self.log_file(job, 'claude-stream')

            def on_line(line: str) -> None:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    log(line)
                    return
                text, f = claude.describe_event(ev)
                facts.update(f)
                if text:
                    for t in text.splitlines():
                        log(t)

            try:
                res = await runner.run(cmd, cwd=self.dir(job), log_file=raw_lf, on_line=on_line,
                                       on_start=lambda proc: self._claude_procs.__setitem__(job.problem, proc))
            finally:
                self._claude_procs.pop(job.problem, None)
        if facts.get('session_id'):
            job.claude_session = facts['session_id']
        if job.problem in self._interrupted:
            return await self._after_interrupt(job, test_errors, facts.get('result'))
        result = facts.get('result')
        added = lessons.append(self.cfg.lessons_file, lessons.from_claude(result), job.problem)
        for lesson in added:
            log(f'new lesson saved to {self.cfg.lessons_file}: {lesson}')
        if test_errors:
            if amend_msg := commitmsg.from_claude(result, amend=True):
                job.claude_result, job.stack_commit = f'COMMIT: {amend_msg}', False  # folded into the fix
            elif commitmsg.from_claude(result):
                job.claude_result, job.stack_commit = result, True  # a commit of its own on top of the fix
            elif await self.dirty(job):  # no message: still never reuse or rewrite the fix's message
                job.claude_result = 'COMMIT: Fix errors found by verifyproblem'
            job.commit_msg_user = None  # what you typed was the fix's message
            if not await self.dirty(job):
                what = 'failed' if res.returncode != 0 or facts.get('is_error') else 'changed nothing'
                return await self._fail(job, jobs.TESTING, f'{test_errors[1]}\n\nClaude\'s attempt to fix the test errors '
                                        f'{what}:\n{result or res.output[-2000:]}')
            if res.returncode != 0 or facts.get('is_error'):
                log(f'Claude stopped with an error after changing files: {(result or "")[:300]}')
            # p still pushes the tested commit without these changes, if its errors were all pre-existing
            log('Claude changed the package to fix the test errors — review the change')
            await self.ready(job)
            return
        job.claude_result = result or job.claude_result
        if res.returncode != 0 or facts.get('is_error'):
            return await self._fail(job, jobs.CLAUDE, f'claude exited {res.returncode}:\n{result or res.output[-2000:]}')
        if await self.has_fix(job):
            await self.ready(job)
        else:
            await self._fail(job, jobs.CLAUDE, 'Claude made no changes:\n\n' + (facts.get('result') or ''))

    def claude_running(self, job: Job) -> bool:
        return job.stage == jobs.CLAUDE and job.problem not in self._interrupted

    async def interrupt_claude(self, job: Job) -> None:
        """Stop the job's headless Claude (or keep it from starting, if it is queued)."""
        if job.stage != jobs.CLAUDE:
            return
        self._interrupted.add(job.problem)
        self._status(job, 'interrupting…')
        self._log(job)('interrupting Claude (at your request)')
        if proc := self._claude_procs.get(job.problem):
            await runner.terminate_group(proc)

    async def _after_interrupt(self, job: Job, test_errors: tuple[str, str] | None, result: str | None) -> None:
        """Interrupted by the user: keep whatever Claude changed (to review) and its session (for `f`)."""
        self._interrupted.discard(job.problem)
        log = self._log(job)
        if await self.dirty(job):
            if test_errors:  # its own commit: never the fix's message
                msg = commitmsg.from_claude(result)
                job.claude_result = f'COMMIT: {msg}' if msg else 'COMMIT: Fix errors found by verifyproblem'
            log('Claude was interrupted; review what it changed so far (x discards it, f resumes Claude)')
            await self.ready(job)
            self._status(job, 'Claude interrupted')
        elif test_errors:
            await self._fail(job, jobs.TESTING, f'{test_errors[1]}\n\nClaude\'s attempt to fix the test errors was '
                                               'interrupted before it changed anything.')
        else:
            log('Claude was interrupted before it changed anything')
            if not await self.ready(job):  # e.g. our earlier commit is still up for review
                self._set(job, jobs.FIXING, 'Claude interrupted')

    async def ready(self, job: Job) -> bool:
        """fixing → review, if there is something to review."""
        if not await self.has_fix(job):
            return False
        self._set(job, jobs.REVIEW)
        self.hooks.attention(job, f'{job.problem}: ready for review')
        return True

    async def diff(self, job: Job) -> DiffInfo:
        async with self.git_lock(job):
            return await self._diff(job)

    async def _diff(self, job: Job) -> DiffInfo:
        d = self.dir(job)
        untracked = await runner.capture(['git', 'ls-files', '--others', '--exclude-standard', '-z'], cwd=d)
        files = [f for f in untracked.output.split('\0') if f]
        if files:  # make new files show up in the diff (and get committed by `git add -A`)
            await runner.capture(['git', 'add', '--intent-to-add', '--', *files], cwd=d)
        base = 'HEAD'
        # (with stack_commit, only the changes that become the next commit)
        if job.commit_sha and job.base_sha and not job.stack_commit and await self._head(job) == job.commit_sha:
            base = job.base_sha  # show the whole fix: our commit, also after it has been pushed (job done)
        r = await runner.capture(['git', '--no-optional-locks', 'diff', '--no-color', '--no-ext-diff', '-U2', base], cwd=d)
        return DiffInfo(r.output, chardiff.parse_unified(r.output), base)

    async def approve(self, job: Job, message: str) -> None:
        """review → commit → test → push → done"""
        if not message.strip():
            return await self._fail(job, jobs.COMMITTING, 'empty commit message')
        if not await self.commit(job, message.strip()):
            return
        await self.test(job)

    async def commit(self, job: Job, message: str) -> bool:
        log = self._log(job)
        d = self.dir(job)
        self._set(job, jobs.COMMITTING)
        lf = self.log_file(job, 'git')
        amend = False
        async with self.git_lock(job):
            r = await runner.git(['add', '-A'], cwd=d, log_file=lf, on_line=log)
            if not r.ok:
                error = f'git add -A failed:\n{r.output}'
            else:
                amend = bool(job.commit_sha and not job.pushed and not job.stack_commit
                             and await self._head(job) == job.commit_sha)
                args = ['commit', '--amend', '-m', message] if amend else ['commit', '-m', message]
                r = await runner.git(args, cwd=d, log_file=lf, on_line=log)
                error = None if r.ok else f'git {" ".join(args[:2])} failed:\n{r.output}'
        if error:
            await self._fail(job, jobs.COMMITTING, error)
            return False
        job.commit_sha = await self._head(job)
        job.commit_msg = message
        job.stack_commit = False
        log(f'committed {job.commit_sha[:10]}{" (amended)" if amend else ""}: {message}')
        return True

    async def test(self, job: Job) -> None:
        log = self._log(job)
        self._set(job, jobs.TESTING, 'queued')
        job.tests = {}
        job.tested_sha = job.commit_sha
        ticket = next(self._test_ticket)
        running: list[str] = []

        def show(label: str, add: bool) -> None:
            running.append(label) if add else running.remove(label)
            self._status(job, ' + '.join(f'{r}…' for r in running) if running else 'queued')

        async def verify(name: str, argv: list[str]) -> VerifyResult:
            # One slot per verifier, held through its baseline check so that a later problem can't take
            # the slot in between.
            async with self.test_slots(ticket):
                show(name, True)
                try:
                    cmd = [a.replace('{dir}', str(self.dir(job))) for a in argv]
                    res = await runner.run(cmd, cwd=self.cfg.problems_dir, log_file=self.log_file(job, name), on_line=log,
                                           env=UNBUFFERED)
                finally:
                    show(name, False)
                vr = parse_output(name, res.output, res.returncode)
                job.tests[name] = vr.to_dict()
                log(vr.summary())
                self.hooks.changed(job)
                if not vr.passed:
                    show(f'baseline {name}', True)
                    try:
                        await self._baseline(job, vr)
                    finally:
                        show(f'baseline {name}', False)
                    job.tests[name] = vr.to_dict()
            return vr

        async def semantic_review() -> None:
            show('review', True)
            try:
                await self._review(job)
            finally:
                show('review', False)

        reviewing = asyncio.create_task(semantic_review()) if self.cfg.review else None
        try:
            results = await asyncio.gather(*(verify(n, a) for n, a in self.cfg.verifiers.items()))
            if reviewing:
                await reviewing
        finally:
            if reviewing and not reviewing.done():
                reviewing.cancel()
        rv = job.review if self.cfg.review else None
        review_blocks = review.blocking(rv)
        failed = [vr for vr in results if not vr.passed]
        if failed:
            lines = []
            for vr in failed:
                lines.append(vr.summary())
                if vr.missing_toolchains:
                    lines.append(f'  missing toolchain(s): {", ".join(vr.missing_toolchains)} — run `kfix doctor`')
                for i, e in enumerate(vr.errors):
                    tag = ''
                    if vr.preexisting is not None and i < len(vr.preexisting):
                        tag = '[pre-existing] ' if vr.preexisting[i] else '[NEW] '
                    lines.append(f'  {tag}{e.splitlines()[0]}')
                if vr.note:
                    lines.append(f'  {vr.note}')
            message = '\n'.join(lines)
            if review_blocks:
                message += '\n\n' + review.describe(rv)
            fixable = [vr for vr in failed if vr.errors]
            if self.cfg.auto_test_fix and fixable and not job.test_fix_tried and not await self.dirty(job):
                job.test_fix_tried = True
                log('tests failed: giving Claude one attempt to fix the errors')
                return await self.run_claude(job, test_errors=(self._errors_for_claude(fixable), message))
            return await self._fail(job, jobs.TESTING, message)
        if review_blocks:
            return await self._fail(job, jobs.TESTING, review.describe(rv) + (
                '\n\nThe verifiers passed. r → review to change the fix or its message (m), '
                'R to test and review again, p to push anyway.'))
        if rv:
            for line in review.describe(rv).splitlines():
                log(line)
        await self.push(job)

    async def _review(self, job: Job) -> None:
        """Semantic review of base_sha..commit_sha by a second model; sets job.review. An OK verdict for the
        same commit is reused (e.g. on R after a flaky verifier)."""
        sha = job.commit_sha
        if job.review and job.review.get('sha') == sha and job.review.get('verdict') == review.OK:
            self._log(job)('review: reusing the OK verdict for this commit')
            return
        job.review = None
        d = self.dir(job)
        base = job.base_sha or f'origin/{self.cfg.branch}'
        patch = await runner.capture(['git', '--no-pager', 'log', '-p', '--reverse', '-M', '--no-color',
                                      '--no-ext-diff', '--format=commit %h%nmessage: %s%n%b', f'{base}..{sha}'], cwd=d)
        if not patch.ok or not patch.output.strip():
            job.review = {'sha': sha, 'verdict': None, 'text': '', 'error': f'no commits to review ({base}..{sha})'}
            return
        render = self.cfg.render_dir / job.problem / 'review'
        render.mkdir(parents=True, exist_ok=True)
        prompt = review.build_prompt(job.problem, d, job.issue, patch.output, render)
        facts: dict = {}
        log = self._log(job)

        def on_line(line: str) -> None:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                return
            text, f = claude.describe_event(ev)
            facts.update(f)
            if text:
                for t in text.splitlines():
                    log('review ' + t)

        async with self.review_sem:
            res = await runner.run(review.cmd(prompt, render, self.cfg.review_model), cwd=d,
                                   log_file=self.log_file(job, 'review'), on_line=on_line)
        text = facts.get('result') or ''
        verdict = review.parse(text)
        error = None
        if verdict is None:
            error = f'reviewer exited {res.returncode}' if res.returncode or facts.get('is_error') else 'no VERDICT line'
        body = '\n'.join(ln for ln in text.strip().splitlines() if not review.parse(ln))
        job.review = {'sha': sha, 'verdict': verdict, 'text': body.strip() or (res.output[-1500:] if error else ''),
                      'error': error}
        self.hooks.changed(job)

    @staticmethod
    def _errors_for_claude(failed: list[VerifyResult], limit: int = 12000) -> str:
        parts = []
        for vr in failed:
            parts.append(f'{vr.name}: {vr.summary()}')
            for i, e in enumerate(vr.errors):
                tag = ''
                if vr.preexisting is not None and i < len(vr.preexisting):
                    tag = '[pre-existing] ' if vr.preexisting[i] else '[NEW] '
                e = e if len(e) <= 2000 else e[:2000] + ' …(cut)'
                parts.append(f'- {tag}{e}')
        text = '\n'.join(parts)
        return text if len(text) <= limit else text[:limit] + '\n…(more errors cut)'

    @staticmethod
    def ignorable_errors(job: Job) -> int:
        """Number of test errors if the tested commit failed ONLY on pre-existing errors, else 0.

        That is when the job failed testing, or is in review with changes from Claude's attempt at the
        test errors on top of the tested commit (pushing then discards those changes)."""
        # tested_sha is None for jobs tested by an older kfix: their tests are for commit_sha
        if not job.tests or job.tested_sha not in (None, job.commit_sha):
            return 0
        failed_testing = job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING
        after_attempt = job.stage == jobs.REVIEW and job.test_fix_tried
        if not (failed_testing or after_attempt):
            return 0
        failed = [vr for vr in map(VerifyResult.from_dict, job.tests.values()) if not vr.passed]
        if not failed or not all(vr.only_preexisting for vr in failed):
            return 0
        return sum(len(vr.errors) for vr in failed)

    @classmethod
    def override_summary(cls, job: Job) -> str:
        """What `p` would ignore ('' if p is not possible): pre-existing test errors and/or the review's
        objection (or unfinished review) — never a NEW error."""
        if not job.tests or job.tested_sha not in (None, job.commit_sha):
            return ''
        failed_testing = job.stage == jobs.FAILED and job.failed_stage == jobs.TESTING
        after_attempt = job.stage == jobs.REVIEW and job.test_fix_tried
        if not (failed_testing or after_attempt):
            return ''
        failed = [vr for vr in map(VerifyResult.from_dict, job.tests.values()) if not vr.passed]
        n = cls.ignorable_errors(job)
        if failed and not n:
            return ''
        parts = [f'{n} pre-existing test error(s)'] if n else []
        rv = job.review
        if rv and rv.get('sha') == job.commit_sha and review.blocking(rv):
            parts.append(f'the review\'s verdict {rv["verdict"]}' if rv.get('verdict') else 'the unfinished review')
        return ' and '.join(parts)

    async def push_ignoring_preexisting(self, job: Job) -> None:
        """The user's explicit override of the zero-error gate and the review; never called automatically."""
        ignored = self.override_summary(job)
        if not ignored:
            return await self._fail(job, jobs.TESTING, (job.error or '') + '\n\nnot pushed: not all errors are pre-existing')
        log = self._log(job)
        if await self.dirty(job) and await self._head(job) == job.commit_sha:
            # Claude's attempt (uncommitted) didn't solve it: back to exactly the commit that was tested.
            log(f'discarding changes made after the tested commit {job.commit_sha[:10]}')
            lf = self.log_file(job, 'git')
            async with self.git_lock(job):
                await runner.git(['reset', '--hard', job.commit_sha], cwd=self.dir(job), log_file=lf, on_line=log)
                await runner.git(['clean', '-fd'], cwd=self.dir(job), log_file=lf, on_line=log)
            job.stack_commit = False
        log(f'pushing anyway: the user chose to ignore {ignored}')
        await self.push(job)
        if job.stage == jobs.DONE:
            job.status += f' ({ignored} ignored)'
            self.hooks.changed(job)

    async def _baseline(self, job: Job, vr: VerifyResult) -> None:
        """Diagnostic only: run the failing verifier on origin/<branch> and tag errors pre-existing/new."""
        log = self._log(job)
        d = self.dir(job)
        parent = self.cfg.baseline_dir / f'{job.problem}-{vr.name}-{time.time_ns()}'
        wt = parent / job.problem
        parent.mkdir(parents=True, exist_ok=True)
        lf = self.log_file(job, f'baseline-{vr.name}')
        async with self.git_lock(job):  # baselines of several verifiers may run at once
            r = await runner.git(['worktree', 'add', '--detach', str(wt), f'origin/{self.cfg.branch}'], cwd=d, log_file=lf, on_line=log)
        if not r.ok:
            vr.note = 'baseline check failed (git worktree add)'
            return
        try:
            argv = self.cfg.verifiers[vr.name]
            cmd = [a.replace('{dir}', str(wt)) for a in argv]
            res = await runner.run(cmd, cwd=self.cfg.problems_dir, log_file=lf, on_line=log, env=UNBUFFERED)
            base = parse_output(vr.name, res.output, res.returncode)
            known = {normalize_error(e, str(wt)) for e in base.errors}
            vr.preexisting = [normalize_error(e, str(d)) in known for e in vr.errors]
            vr.note = f'baseline (origin/{self.cfg.branch}): {base.summary()}'
        finally:
            async with self.git_lock(job):
                await runner.git(['worktree', 'remove', '--force', str(wt)], cwd=d, log_file=lf)
            shutil.rmtree(parent, ignore_errors=True)

    async def push(self, job: Job) -> None:
        log = self._log(job)
        d = self.dir(job)
        self._set(job, jobs.PUSHING)
        if await self.dirty(job):
            return await self._fail(job, jobs.PUSHING, 'working tree changed after approval — review again (r)')
        if job.commit_sha and await self._head(job) != job.commit_sha:
            return await self._fail(job, jobs.PUSHING, f'HEAD is no longer the approved commit {job.commit_sha[:10]}')
        args = ['push'] + (['--dry-run'] if self.cfg.no_push else []) + ['origin', f'HEAD:{self.cfg.branch}']
        r = await runner.git(args, cwd=d, log_file=self.log_file(job, 'git'), on_line=log)
        if not r.ok:
            return await self._fail(job, jobs.PUSHING, f'git {" ".join(args)} failed:\n{r.output}')
        job.pushed = not self.cfg.no_push
        status = 'dry run — not pushed' if self.cfg.no_push else f'pushed {job.commit_sha[:10] if job.commit_sha else ""}'
        note = ''
        label = self.cfg.pushed_label
        if job.pushed and job.issue and label:
            # The fix is pushed either way, so a labelling problem is reported but never fails the job.
            if label in job.issue.get('labels', []):
                log(f'issue #{job.issue["number"]} already has the label {label!r}')
            else:
                try:
                    await github.add_label(job.issue.get('repo') or self.cfg.issue_repo, int(job.issue['number']), label)
                    job.issue.setdefault('labels', []).append(label)
                    log(f'labelled issue #{job.issue["number"]} {label!r}')
                    status += f', labelled "{label}"'
                except Exception as e:  # noqa: BLE001
                    log(f'could not label issue #{job.issue["number"]}: {e}')
                    status += ', LABEL FAILED'
                    note = f' — but adding the label "{label}" failed (see Log)'
        self._set(job, jobs.DONE, status)
        self.hooks.attention(job, f'{job.problem}: {"dry-run push OK" if self.cfg.no_push else "pushed"}'
                                  + (f' — {job.issue["url"]}' if job.issue else '') + note)

    async def discard(self, job: Job) -> None:
        """Throw away all local changes, including our unpushed commit."""
        log = self._log(job)
        d = self.dir(job)
        lf = self.log_file(job, 'git')
        target = job.base_sha or 'HEAD'
        async with self.git_lock(job):
            await runner.git(['reset', '--hard', target], cwd=d, log_file=lf, on_line=log)
            await runner.git(['clean', '-fd'], cwd=d, log_file=lf, on_line=log)
        job.commit_sha = None
        job.tests = {}
        job.test_fix_tried = False
        job.stack_commit = False
        job.review = None
        self._set(job, jobs.FIXING, 'changes discarded')

    async def retry(self, job: Job) -> None:
        if job.kind == 'search':
            await self.run_search(job)
            return
        stage = job.failed_stage
        if stage in (jobs.NEW, jobs.CLONING, None):
            await self.start(job)
        elif stage in (jobs.CLAUDE, jobs.COMMITTING, jobs.REVIEW):
            self._set(job, jobs.FIXING)
            await self.ready(job)
        elif stage == jobs.TESTING:
            if await self.dirty(job):
                self._set(job, jobs.FIXING)
                await self.ready(job)
            else:
                await self.test(job)
        elif stage == jobs.PUSHING:
            await self.push(job)

    async def render(self, job: Job) -> list[Path]:
        log = self._log(job)
        out = self.cfg.render_dir / job.problem
        shutil.rmtree(out / 'html', ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        lf = self.log_file(job, 'render')
        produced = []
        r = await runner.run(['problem2html', '-d', str(out / 'html'), str(self.dir(job))], cwd=out, log_file=lf, on_line=log)
        if r.ok and (out / 'html' / 'index.html').is_file():
            produced.append(out / 'html' / 'index.html')
        pdf = out / f'{job.problem}.pdf'
        r = await runner.run(['problem2pdf', '-o', str(pdf), str(self.dir(job))], cwd=out, log_file=lf, on_line=log)
        if r.ok and pdf.is_file():
            produced.append(pdf)
        return produced
