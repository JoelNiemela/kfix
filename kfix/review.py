"""Semantic review: a second model (Sonnet by default) reads the issue and the commits about to be pushed
and checks that the change makes sense — the verifiers only check that the package isn't broken."""

from __future__ import annotations

import re
from pathlib import Path

OK, PROBLEM, INCOMPLETE, MESSAGE = 'OK', 'PROBLEM', 'INCOMPLETE', 'MESSAGE'
VERDICTS = (OK, PROBLEM, INCOMPLETE, MESSAGE)

# Read-only: the reviewer looks, renders into the render dir, and changes nothing.
TOOLS = ','.join([
    'Read', 'Glob', 'Grep',
    'Bash(problem2pdf:*)', 'Bash(problem2html:*)', 'Bash(pdftotext:*)',
    'Bash(ls:*)', 'Bash(cat:*)', 'Bash(head:*)', 'Bash(tail:*)', 'Bash(wc:*)', 'Bash(grep:*)',
    'Bash(diff:*)', 'Bash(file:*)', 'Bash(sort:*)', 'Bash(uniq:*)',
])
DISALLOWED = 'Edit,Write,NotebookEdit'
MAX_PATCH = 80_000

_VERDICT = re.compile(r'^\s*\**VERDICT:?\**:?\s*\**\s*([A-Z]+)', re.MULTILINE)


def build_prompt(problem: str, problem_dir: Path, issue: dict | None, patch: str, render_dir: Path) -> str:
    if issue:
        issue_txt = (f'GitHub issue #{issue["number"]}: {issue["title"]}\n\n'
                     f'{issue.get("body") or "(no body)"}')
    else:
        issue_txt = '(no GitHub issue: the fix was described to the fixer directly; judge correctness only)'
    if len(patch) > MAX_PATCH:
        patch = patch[:MAX_PATCH] + '\n…(patch cut; read the files for the rest)'
    return f'''You are reviewing a fix to the Kattis problem package `{problem}` (legacy Kattis problem package
format) before it is pushed. The package, with the fix applied, is checked out at {problem_dir}.
It already passed verifyproblem, so do not re-check that the package builds; check that the change
makes logical and semantic sense. Do not change any file.

The issue it fixes:
<issue>
{issue_txt}
</issue>

The commit(s) to be pushed, oldest first (message and patch):
<commits>
{patch}
</commits>

Check:
1. Every point the issue asks for is done. If one is left out, decide whether that was right (the
   point is wrong, optional, or needs a human); if it was not right, the verdict is INCOMPLETE.
2. The change is correct: facts agree with the rest of the package (e.g. a changed bound agrees with
   input_format_validators/, the data and the other statement parts; a changed sample with data/sample),
   math and LaTeX mean what was intended, and the meaning of the statement is unchanged except where
   the issue asks for it. If statements exist in several languages, the same error is fixed in all.
   If LaTeX changed in a way that might not render, check it, writing output only under {render_dir}:
     problem2pdf -o {render_dir}/review.pdf {problem_dir}
     problem2html -d {render_dir}/review-html {problem_dir}
3. Nothing unrelated or destructive: no data deleted or regenerated, no expected answers changed, no
   submission deleted or its verdict changed, no validator weakened, no unrelated edits.
   Exception, expected and not "unrelated": the package must pass verifyproblem with zero errors before
   it is pushed, so the fixer also repairs errors the verifier reports that were there before the fix,
   usually in a commit of its own, e.g.:
   - a Python 2 file renamed from .py to .py2 (Kattis runs .py as Python 3);
   - a missing `#include <cassert>` (or another header) added;
   - an identifier renamed that clashes with a newer standard library name (`data`, `size`, ... under
     `using namespace std`);
   - a call that newer compilers reject (`gets`, `__popcount` on a signed type) replaced by its
     equivalent.
   Judge such repairs only on whether they are needed and behaviour-preserving: same algorithm, same
   output, same verdict directory. Do not call them unrelated to the issue.
4. Each commit message describes what that commit changes (not more, not less, not something else).
   A repair commit like those in 3 should say what it repairs, not repeat the issue's fix.

Do not object to matters of style or taste, or to problems that were there before the fix and that the
issue doesn't mention (list those as notes). Be brief: one line per finding, with file and line.

Finish your reply with exactly one line, the last one:
VERDICT: OK          — correct and complete (notes allowed)
VERDICT: PROBLEM     — something in the change is wrong, unrelated or destructive
VERDICT: INCOMPLETE  — part of the issue is not done and should have been
VERDICT: MESSAGE     — the change is fine but a commit message does not describe its commit
'''


def cmd(prompt: str, render_dir: Path, model: str | None) -> list[str]:
    c = ['claude', '-p', prompt, '--output-format', 'stream-json', '--verbose',
         '--allowedTools', TOOLS, '--disallowedTools', DISALLOWED, '--add-dir', str(render_dir)]
    if model:
        c += ['--model', model]
    return c


def parse(result: str | None) -> str | None:
    """The verdict of the reviewer's reply (the last VERDICT line), or None."""
    found = [v for v in _VERDICT.findall(result or '') if v in VERDICTS]
    return found[-1] if found else None


def blocking(rv: dict | None) -> bool:
    """A finished review that objects, or a review that did not finish."""
    return bool(rv) and rv.get('verdict') != OK


def describe(rv: dict) -> str:
    if rv.get('verdict') is None:
        return f'review (semantic check) did not finish: {rv.get("error") or "no VERDICT line"}\n{rv.get("text") or ""}'.rstrip()
    return f'review (semantic check): {rv["verdict"]}\n{rv.get("text") or ""}'.rstrip()
