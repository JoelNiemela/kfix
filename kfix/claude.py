"""Claude integration: prompt, headless (`claude -p`, stream-json) runs and parsing."""

from __future__ import annotations

import json
from pathlib import Path

# Read-only shell commands are allowed so that compound inspection commands (`cat a; wc -l b`) aren't
# refused in -p mode. No `find` (it has -exec/-delete) and no interpreters.
# `mv` is the one command that changes files: renames (e.g. a Python 2 submission to .py2) can't be done
# with Edit/Write.
ALLOWED_TOOLS = ','.join([
    'Read', 'Edit', 'Write', 'Glob', 'Grep',
    'Bash(problem2pdf:*)', 'Bash(problem2html:*)', 'Bash(pdftotext:*)',
    'Bash(ls:*)', 'Bash(cat:*)', 'Bash(head:*)', 'Bash(tail:*)', 'Bash(wc:*)', 'Bash(grep:*)',
    'Bash(diff:*)', 'Bash(file:*)', 'Bash(sort:*)', 'Bash(uniq:*)', 'Bash(echo:*)',
    'Bash(mv:*)',
    # to test a repair: kfix runs verifyproblem on the package anyway; -fsyntax-only writes no files
    'Bash(verifyproblem:*)', 'Bash(g++ -fsyntax-only:*)',
])


def commands_section(problem_dir: Path) -> str:
    """How to run commands headless. Nobody approves anything, so a Bash call is refused unless every part
    of it is allowed: in kfix's logs `cd x && ...`, `D=...; problem2pdf ...; echo $?` and the like were
    refused hundreds of times, even when each command was allowed."""
    return f'''Running commands: no human is there to approve anything, so a Bash call is refused unless every
command in it is allowed: problem2pdf, problem2html, pdftotext, ls, cat, head, tail, wc, grep, diff,
file, sort, uniq, echo, mv, verifyproblem, g++ -fsyntax-only. Pipes and chains of these (`|`, `;`,
`&&`, `2>&1`) are fine. Refused: shell variables (`D=...`, `$D`), `$?`, `$(...)`, loops, `cd` (your
working directory is already {problem_dir}; use full paths), and any other program (python3, find, sed
-i, ...). Use the Edit tool to change files. To test a repair, run e.g.
`verifyproblem {problem_dir} -p submissions` (the directory first; parts: config, data, graders,
statement, submissions, validators) or `g++ -fsyntax-only -std=gnu++17 <file>`.
'''

STYLE_EXAMPLES = '''\
Fix typo in problem statement: "arrangment" to "arrangement"
Fix typo in problem statement: "How they know" to "How do they know"
Fix LaTeX rendering error in problem statement
Un-comment figure \\caption{}
Replace transparent with white in the Danish flag figure, to fix dark-mode issues'''


def lessons_section(lessons_text: str, lessons_file: Path | None, interactive: bool) -> str:
    known = (f'Lessons from earlier kfix runs (apply them where relevant):\n{lessons_text}\n\n' if lessons_text
             else '')
    if interactive and lessons_file:
        how = f'append it as one `- ` bullet at the end of {lessons_file} (change nothing else in that file)'
    else:
        how = 'add a line of the form\nLESSON: <one or two sentences>\nbefore your COMMIT (or AMEND) line'
    return known + f'''If you hit a mistake or pitfall that will likely recur in OTHER Kattis problems (not one specific to
this problem, and not already listed above), {how}. Only general, reusable lessons; most runs add none.
'''


def build_prompt(problem_id: str, problem_dir: Path, issue: dict | None, render_dir: Path,
                 lessons_text: str = '', lessons_file: Path | None = None, interactive: bool = False) -> str:
    if issue:
        issue_txt = (
            f'GitHub issue #{issue["number"]} ({issue["url"]})\n'
            f'Title: {issue["title"]}\n'
            f'Labels: {", ".join(issue.get("labels", [])) or "-"}\n\n'
            f'{issue.get("body") or "(no body)"}'
        )
    else:
        issue_txt = '(no GitHub issue given — the user will describe the problem)'
    return f'''You are fixing a reported issue in the Kattis problem package `{problem_id}`
(legacy Kattis problem package format), checked out at {problem_dir}.

{issue_txt}

Rules:
- Make the smallest change that fixes the issue. Keep the author's wording and LaTeX style elsewhere.
- If the statement exists in several languages (problem_statement/problem.*.tex) and the same
  error is present in the other languages, fix it there too.
- Only edit files inside {problem_dir}. Do not create new files there, and do not run git.
- To rename a file, use `mv` with both paths inside {problem_dir} (plain `mv`, not `git mv`).
- If you change LaTeX, check that it renders, writing output ONLY under {render_dir}:
    problem2pdf -o {render_dir}/check.pdf {problem_dir}
    problem2html -d {render_dir}/html {problem_dir}
  The HTML statement uses MathJax for math: text inside \\texttt/\\mbox/\\text in math mode is shown literally.
- If the issue is invalid, already fixed, or needs a decision from a human, change nothing and explain why.

{'' if interactive else commands_section(problem_dir)}
{lessons_section(lessons_text, lessons_file, interactive)}
Finish your reply with exactly one line of the form
COMMIT: <commit message>
— a single-line commit message in this repository's style, e.g.:
{STYLE_EXAMPLES}
'''


def build_test_fix_prompt(problem_dir: Path, errors: str, resumed: bool, lessons_text: str = '') -> str:
    intro = ('' if resumed else
             f'You are working on the Kattis problem package checked out at {problem_dir} '
             '(legacy Kattis problem package format). A fix for a reported issue is already committed there.\n\n')
    return f'''{intro}The fix was committed and the package was tested with verifyproblem. The tests failed with
the errors below. [pre-existing] errors also occur on origin/main without the fix; [NEW] ones do not.
The package must pass with zero errors before the fix can be pushed. You get one attempt to fix them.

{errors}

Rules:
- Fix only these errors, with the smallest change. Do not work on anything else.
- [NEW] errors were most likely caused by the fix: correct the fix.
- Broken or outdated package parts may be repaired non-destructively, e.g. renaming a Python 2 file
  from .py to .py2 with `mv`, fixing a syntax or compatibility error in a validator or submission,
  or updating an outdated problem.yaml/config key.
- Never delete or regenerate test data, never change expected answers, never delete submissions,
  never change a submission's intended verdict, and never weaken a validator or checker.
- If an error needs more than that (a real bug in the solutions or data, a missing toolchain, a
  judgement call), leave it, change nothing for it, and explain why.
- Only edit files inside {problem_dir}; do not run git. Your changes go to the user for review.

{commands_section(problem_dir)}
{lessons_section(lessons_text, None, False)}
Your changes become a commit of their own on top of the fix (the fix's commit and message stay as
they are), unless you correct the fix itself. Finish your reply with exactly one of these lines:
COMMIT: <commit message>
— a separate commit: a single-line message describing ONLY what you change now (e.g. "Rename Python 2
  submissions from .py to .py2"), in this repository's style. Use this for repairs of other package parts.
AMEND: <commit message>
— only if you corrected the fix itself (e.g. a [NEW] error it caused) and changed nothing else: your
  change is folded into the fix's commit, and this single-line message describes the whole corrected fix.
'''


def followup_rules(errors: str | None) -> str:
    """Added to a feedback (or fresh) Claude run once the fix is committed: where the change goes, and
    the current test errors, which a resumed session may not have seen (or only cut short)."""
    out = ''
    if errors:
        out += f'''

The package currently fails verifyproblem with these errors ([pre-existing] errors also occur on
origin/main without the fix; [NEW] ones do not):

{errors}
'''
    out += '''

The fix is already committed. If you change files, finish your reply with exactly one of these lines:
COMMIT: <commit message>
— a separate commit on top: a single-line message describing ONLY what you change now (e.g. "Add
  missing #include <cassert> to C++ submissions"), in this repository's style. Use this for repairs of
  other package parts; the earlier commits and their messages stay as they are.
AMEND: <commit message>
— only if you corrected the most recent commit itself: your change is folded into it, and this
  single-line message must describe that whole commit (its earlier change and yours).
'''
    return out


def headless_cmd(prompt: str, render_dir: Path, resume: str | None = None, model: str | None = None) -> list[str]:
    cmd = ['claude', '-p', prompt, '--output-format', 'stream-json', '--verbose',
           '--permission-mode', 'acceptEdits', '--allowedTools', ALLOWED_TOOLS, '--add-dir', str(render_dir)]
    if resume:
        cmd += ['--resume', resume]
    if model:
        cmd += ['--model', model]
    return cmd


def interactive_cmd(prompt: str, render_dir: Path, model: str | None = None,
                    lessons_dir: Path | None = None) -> list[str]:
    # The prompt goes first: --add-dir is variadic and would swallow a trailing positional argument.
    cmd = ['claude', prompt, '--add-dir', str(render_dir)]
    if lessons_dir:
        cmd += ['--add-dir', str(lessons_dir)]
    if model:
        cmd += ['--model', model]
    return cmd


def _short(value, n: int = 100) -> str:
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    s = s.replace('\n', '⏎ ')
    return s if len(s) <= n else s[: n - 1] + '…'


def describe_event(ev: dict) -> tuple[str | None, dict]:
    """Turn one stream-json event into a log line (or None) plus extracted facts
    (session_id, result, is_error, cost)."""
    facts: dict = {}
    t = ev.get('type')
    if 'session_id' in ev:
        facts['session_id'] = ev['session_id']
    if t == 'system' and ev.get('subtype') == 'init':
        return f'claude: session {ev.get("session_id")} model {ev.get("model")}', facts
    if t == 'assistant':
        parts = []
        for block in ev.get('message', {}).get('content', []):
            if block.get('type') == 'text' and block.get('text', '').strip():
                parts.append('claude: ' + _short(block['text'], 300))
            elif block.get('type') == 'tool_use':
                inp = block.get('input', {})
                arg = inp.get('file_path') or inp.get('command') or inp.get('pattern') or inp
                parts.append(f'tool: {block.get("name")}({_short(arg)})')
        return ('\n'.join(parts) or None), facts
    if t == 'user':
        for block in ev.get('message', {}).get('content', []) if isinstance(ev.get('message', {}).get('content'), list) else []:
            if block.get('type') == 'tool_result' and block.get('is_error'):
                return f'tool error: {_short(block.get("content"), 200)}', facts
        return None, facts
    if t == 'result':
        facts['result'] = ev.get('result')
        facts['is_error'] = bool(ev.get('is_error')) or ev.get('subtype') != 'success'
        facts['cost'] = ev.get('total_cost_usd')
        return f'claude finished: {ev.get("subtype")} in {ev.get("num_turns")} turns, ${ev.get("total_cost_usd") or 0:.3f}', facts
    return None, facts
