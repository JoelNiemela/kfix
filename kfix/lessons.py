"""Shared memory for kfix's Claude runs: general lessons learned while fixing problems.

Every Claude prompt includes the file's lessons. A headless Claude adds one by ending its reply with a
`LESSON: <text>` line, which kfix appends (so parallel runs never race on the file); an interactive Claude
appends a bullet itself. The file is plain Markdown: edit or prune it by hand at any time.
"""

from __future__ import annotations

import datetime
import fcntl
import re
from pathlib import Path

HEADER = '''\
# kfix lessons

General lessons for Claude when fixing Kattis problem packages, one bullet each, shown in every kfix
Claude prompt. Claude adds them with `LESSON:` lines; edit or delete them freely.

'''

SEED = [
    'Python 2 code (`print x` statements, `raw_input`, `xrange`, integer `/`) in a `.py` file is run as '
    'Python 3 and fails. Rename the file to `.py2` with `mv` instead of porting the code.',
]

_LESSON_LINE = re.compile(r'^\s*LESSON:\s*(.+?)\s*$', re.MULTILINE)
_BULLET = re.compile(r'^- (?:\[[^\]]*\] )?(.*)$')


def ensure(path: Path) -> None:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(HEADER + ''.join(f'- {s}\n' for s in SEED))


def read(path: Path) -> str:
    """The lessons, without the file's header, or '' if there are none."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return ''
    return '\n'.join(l for l in text.splitlines() if l.startswith('- ') or l.startswith('  ')).strip()


def from_claude(result_text: str | None) -> list[str]:
    if not result_text:
        return []
    out = []
    for m in _LESSON_LINE.findall(result_text):
        m = m.strip()
        if len(m) >= 2 and m[0] == m[-1] == '`' and m.count('`') == 2:
            m = m[1:-1].strip()
        if m:
            out.append(m)
    return out


def _norm(s: str) -> str:
    return ' '.join(s.lower().split())


def append(path: Path, new: list[str], problem: str) -> list[str]:
    """Append lessons not already in the file; returns the ones added."""
    if not new:
        return []
    ensure(path)
    with path.open('r+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        text = f.read()
        known = {_norm(m.group(1)) for l in text.splitlines() if (m := _BULLET.match(l))}
        added = []
        for lesson in new:
            if _norm(lesson) not in known:
                known.add(_norm(lesson))
                added.append(lesson)
        if added:
            stamp = f'[{datetime.date.today().isoformat()} {problem}]'
            f.write(('' if text.endswith('\n') or not text else '\n') + ''.join(f'- {stamp} {l}\n' for l in added))
    return added
