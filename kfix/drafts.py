"""Draft issues: a headless Claude searches (e.g. statements on open.kattis.com) and reports findings as
DRAFT lines; kfix turns each into a job in the `draft` stage. Nothing is filed on GitHub until the user
accepts a draft and confirms (app.py); this module only builds prompts, parses and formats."""

from __future__ import annotations

import json
import re

# Read-only. curl reads web pages; gh only lists/views. No Edit/Write, no gh writes.
TOOLS = ','.join([
    'Read', 'Glob', 'Grep',
    'Bash(curl:*)', 'Bash(gh issue list:*)', 'Bash(gh issue view:*)', 'Bash(gh repo list:*)',
    'Bash(gh label list:*)',
    'Bash(ls:*)', 'Bash(cat:*)', 'Bash(head:*)', 'Bash(tail:*)', 'Bash(wc:*)', 'Bash(grep:*)',
    'Bash(sort:*)', 'Bash(uniq:*)', 'Bash(diff:*)', 'Bash(pdftotext:*)',
])
DISALLOWED = ','.join([
    'Edit', 'Write', 'NotebookEdit',
    'Bash(gh issue create:*)', 'Bash(gh issue edit:*)', 'Bash(gh issue comment:*)', 'Bash(gh issue close:*)',
    'Bash(gh api:*)', 'Bash(gh pr:*)', 'Bash(git:*)',
])

_PROBLEM = re.compile(r'^[a-z0-9]+$')
_DRAFT = re.compile(r'^\s*`*DRAFT:\s*(\{.*\})\s*`*\s*$')

FORMAT = '''\
- Title: `<problemid>: <short descriptive title>`. For one typo: `<problemid>: typo "X" should be "Y"`
  (X and Y are only the wrong and right word); for a duplicate word: `<problemid>: duplicate "the the" → "the"`.
  Several findings in one problem go in ONE draft, titled by its findings, most serious first, e.g.
  `amazing: missing word "is door" → "is a door", extra word "a the" → "the"`. Never a count like "2 issues".
- Description (plain text, not Markdown): for one finding, ONE line quoting the context from the statement
  in double quotes, wrapped source lines joined (and the language first, if it isn't English). For several: one line `- <short title>` per finding, each followed
  by an indented (two spaces) line with the context.
- Mention a priority only if it is clearly unusual; the default is fine.'''


def build_prompt(request: str, max_drafts: int, open_titles: list[str], busy_problems: list[str]) -> str:
    existing = '\n'.join(open_titles) or '(none)'
    busy = ' '.join(busy_problems) or '(none)'
    return f'''You search Kattis problems for issues and report each one as a DRAFT issue for a human to review.
The request:

<request>
{request}
</request>

Statements are at https://open.kattis.com/problems/<problemid> (the list of problems at
https://open.kattis.com/problems?page=N). Read pages with curl, at most 3 requests in parallel, and keep
any files you write small and under /tmp. Problem packages are private repos kattis-problems/<problemid>.

Rules:
- Report only real, verifiable problems that the request asks for, quoting the text exactly as it appears.
  No matters of taste or style, nothing you are unsure about. Precision matters more than recall.
- You may read GitHub with `gh issue list`/`gh issue view` (repo kattis-problems/issue-tracker), but never
  create, edit, comment on or close anything on GitHub, and change no files. The human files the drafts.
- Skip anything already reported in these open issues:
{existing}
- Skip these problems (already being worked on): {busy}
- Stop after {max_drafts} drafts.

Issue format:
{FORMAT}

Report each draft AS SOON AS you have verified it (don't save them for the end), as ONE line of JSON
in your reply text:
DRAFT: {{"problem": "<problemid>", "title": "<title>", "description": "<description, \\n between lines>", "labels": ["statement"]}}
Use the label "statement" for statement problems; for other kinds use an existing label of
kattis-problems/issue-tracker (`gh label list -R kattis-problems/issue-tracker`).
Finish with a one-line summary of what you searched.
'''


def cmd(prompt: str, model: str | None) -> list[str]:
    c = ['claude', '-p', prompt, '--output-format', 'stream-json', '--verbose',
         '--allowedTools', TOOLS, '--disallowedTools', DISALLOWED]
    if model:
        c += ['--model', model]
    return c


def parse(text: str | None) -> list[dict]:
    """The valid DRAFT lines in `text`, as {'problem', 'title', 'description', 'labels'}."""
    found = []
    for line in (text or '').splitlines():
        m = _DRAFT.match(line)
        if not m:
            continue
        try:
            d = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        problem = str(d.get('problem', '')).strip()
        title = ' '.join(str(d.get('title', '')).split())
        description = str(d.get('description', '')).strip('\n')
        labels = [str(x) for x in d.get('labels') or [] if str(x).strip()] or ['statement']
        if not _PROBLEM.match(problem) or not title.startswith(f'{problem}:') or not description.strip():
            continue
        found.append({'problem': problem, 'title': title, 'description': description, 'labels': labels})
    return found


def to_text(draft: dict) -> str:
    """For editing: the title, a blank line, the description; `Labels: …` as the last line."""
    return f'{draft["title"]}\n\n{draft["description"]}\n\nLabels: {", ".join(draft["labels"])}\n'


def from_text(text: str, problem: str) -> dict:
    lines = text.strip('\n').splitlines()
    labels = ['statement']
    if lines and lines[-1].startswith('Labels:'):
        labels = [x.strip() for x in lines.pop()[len('Labels:'):].split(',') if x.strip()] or labels
    title = ' '.join(lines[0].split()) if lines else ''
    description = '\n'.join(lines[1:]).strip('\n')
    if not title.startswith(f'{problem}:'):
        raise ValueError(f'the title must start with "{problem}:"')
    if not description.strip():
        raise ValueError('the description is empty')
    return {'title': title, 'description': description, 'labels': labels}


# ---- issue body: the tracker's issue form, escaped like kpp-file --------------------------------
_URL = re.compile(r"https?://[^\s<>\"]*[^\s<>\".,;:!?)\]'’”]")
_BACKSLASH = set('\\`*_[]<>&~|')


def _escape_text(s: str, at_line_start: bool) -> str:
    out: list[str] = []
    ordered = re.match(r'\d{1,9}(?=[.)](\s|$))', s) if at_line_start else None
    for i, c in enumerate(s):
        nxt = s[i + 1] if i + 1 < len(s) else ''
        if c == '$':
            out.append('<span>$</span>')  # GitHub finds $…$ math after backslash escapes
        elif c == '#' and (nxt.isdigit() or (i == 0 and at_line_start)):
            out.append('<span>#</span>')
        elif c == '@' and nxt.isascii() and nxt.isalnum():
            out.append('<span>@</span>')
        elif c == ':' and re.match(r':[a-z0-9_+-]+:', s[i:]):
            out.append('<span>:</span>')
        elif c == '-' and s[max(0, i - 2):i] == 'GH' and nxt.isdigit():
            out.append('<span>-</span>')
        elif c in _BACKSLASH:
            out.append('\\' + c)
        elif i == 0 and at_line_start and c in '>-+=':
            out.append('\\' + c)
        elif ordered and i == ordered.end():
            out.append('\\' + c)
        else:
            out.append(c)
    return ''.join(out)


def md_escape(line: str) -> str:
    out, pos = [], 0
    for m in _URL.finditer(line):
        out.append(_escape_text(line[pos:m.start()], at_line_start=pos == 0))
        out.append(m[0])
        pos = m.end()
    out.append(_escape_text(line[pos:], at_line_start=pos == 0))
    return ''.join(out)


def issue_body(description: str) -> str:
    md = []
    for line in description.splitlines():
        if line.startswith('- '):
            md.append('- ' + md_escape(line[2:]))
        elif line.startswith((' ', '\t')) and line.strip():
            md.append('  ' + md_escape(line.strip()))
        else:
            md.append(md_escape(line) if line.strip() else '')
    return ("### What's wrong?\n\n" + '\n'.join(md).strip('\n')
            + "\n\n### Fixing it\n\n- [ ] I'm willing to implement the fix myself\n")
