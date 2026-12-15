"""GitHub access through `gh`: reads issues. Writes: add_label() after a real push, and create_issue() only
when the user accepts a draft issue and confirms it. kfix never comments on or closes issues."""

from __future__ import annotations

import asyncio
import json
import re

_PROBLEM_ID = re.compile(r'^[a-z0-9]+$')
_ISSUE_URL = re.compile(r'^https?://github\.com/([^/]+/[^/]+)/issues/(\d+)')
_TITLE_ID = re.compile(r'^\s*`?([a-z0-9]+)`?\s*:')
_FIELDS = 'number,title,body,url,labels,state,author,assignees'
_EMAILS: dict[str, str | None] = {}


def parse_target(arg: str, default_repo: str) -> tuple[str, str | int, str | None]:
    """Classify a `kfix add` argument.

    Returns ('issue', number, repo) or ('problem', problem_id, None)."""
    arg = arg.strip()
    if m := _ISSUE_URL.match(arg):
        return 'issue', int(m.group(2)), m.group(1)
    if arg.lstrip('#').isdigit():
        return 'issue', int(arg.lstrip('#')), default_repo
    if _PROBLEM_ID.match(arg):
        return 'problem', arg, None
    raise ValueError(f'not an issue number/URL or problem id: {arg!r}')


def problem_id_from_title(title: str) -> str | None:
    m = _TITLE_ID.match(title or '')
    return m.group(1) if m else None


async def fetch_issue(repo: str, number: int) -> dict:
    proc = await asyncio.create_subprocess_exec(
        'gh', 'issue', 'view', str(number), '-R', repo, '--json', _FIELDS,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f'gh issue view {number} -R {repo} failed: {err.decode().strip()}')
    data = json.loads(out)
    data['repo'] = repo
    data['labels'] = [lab['name'] for lab in data.get('labels', [])]
    return await add_people(data)


async def _public_email(login: str) -> str | None:
    """The e-mail address a user shows on their GitHub profile, if any (most users show none)."""
    if login not in _EMAILS:
        proc = await asyncio.create_subprocess_exec(
            'gh', 'api', f'users/{login}', '--jq', '.email // ""',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return None  # not cached: may be a passing network problem
        _EMAILS[login] = out.decode().strip() or None
    return _EMAILS[login]


async def add_people(issue: dict) -> dict:
    """Reduce gh's author/assignees objects to {'login', 'email'} and look up the public e-mails."""
    async def person(p: dict | None) -> dict | None:
        login = (p or {}).get('login')
        if not login:
            return None
        return {'login': login, 'email': p.get('email') or await _public_email(login)}

    issue['author'] = await person(issue.get('author'))
    issue['assignees'] = [q for q in [await person(a) for a in issue.get('assignees') or []] if q]
    return issue


def format_person(p: dict | None) -> str:
    if not p or not p.get('login'):
        return '?'
    return f'{p["login"]} <{p["email"]}>' if p.get('email') else p['login']


async def add_label(repo: str, number: int, label: str) -> None:
    """Add a label to an issue (the only thing kfix ever writes to GitHub)."""
    proc = await asyncio.create_subprocess_exec(
        'gh', 'issue', 'edit', str(number), '-R', repo, '--add-label', label,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f'gh issue edit {number} -R {repo} --add-label {label!r} failed: {err.decode().strip()}')




async def create_issue(repo: str, title: str, body: str, labels: list[str]) -> tuple[str, int]:
    """File an issue; (url, number). Called ONLY after the user accepted a draft and confirmed it."""
    args = ['gh', 'issue', 'create', '-R', repo, '--title', title, '--body-file', '-']
    for label in labels:
        args += ['--label', label]
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(body.encode())
    if proc.returncode != 0:
        raise RuntimeError(f'gh issue create -R {repo} failed: {err.decode().strip() or out.decode().strip()}')
    url = out.decode().strip().splitlines()[-1]
    m = _ISSUE_URL.match(url)
    if not m:
        raise RuntimeError(f'gh issue create printed no issue URL: {out.decode().strip()!r}')
    return url, int(m.group(2))


async def open_issues(repo: str) -> list[dict]:
    """All open issues of `repo`, in the same shape as fetch_issue()."""
    proc = await asyncio.create_subprocess_exec(
        'gh', 'issue', 'list', '-R', repo, '--state', 'open', '--limit', '5000', '--json', _FIELDS,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f'gh issue list -R {repo} failed: {err.decode().strip()}')
    issues = json.loads(out)
    for data in issues:
        data['repo'] = repo
        data['labels'] = [lab['name'] for lab in data.get('labels', [])]
    return issues


def issues_for_problem(issues: list[dict], problem: str) -> list[dict]:
    """The issues whose title starts with "<problem>:", lowest number first."""
    return sorted((i for i in issues if problem_id_from_title(i['title']) == problem), key=lambda i: i['number'])


def parse_add_input(value: str) -> list[tuple[str, str | None]]:
    """"355 349 xorsist" -> three targets; "349 diffrun" (issue + problem id) -> one target with override."""
    parts = value.split()
    if len(parts) == 2 and _is_issue(parts[0]) and not _is_issue(parts[1]):
        return [(parts[0], parts[1])]
    return [(p, None) for p in parts]


def _is_issue(s: str) -> bool:
    return s.lstrip('#').isdigit() or s.startswith(('http://', 'https://'))
