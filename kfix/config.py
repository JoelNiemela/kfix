"""Configuration: defaults, overridable in ~/.config/kfix/config.toml."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import tomllib

HOME = Path.home()
STATE_DIR = Path(os.environ.get('XDG_STATE_HOME', HOME / '.local' / 'state')) / 'kfix'
DATA_DIR = Path(os.environ.get('XDG_DATA_HOME', HOME / '.local' / 'share')) / 'kfix'
CONFIG_FILE = Path(os.environ.get('XDG_CONFIG_HOME', HOME / '.config')) / 'kfix' / 'config.toml'


@dataclass
class Config:
    problems_dir: Path = HOME / 'problems' / '.kfix-problems'  # kfix's own clones, one per problem
    org: str = 'kattis-problems'
    issue_repo: str = 'kattis-problems/issue-tracker'
    branch: str = 'main'
    error_log: Path = HOME / 'problems' / 'kfix-errors.log'
    claude_concurrency: int = 3
    test_concurrency: int = 2  # verifier runs at once, over all jobs (each verifier also uses -j 3)
    claude_model: str | None = None
    focus_context: int = 60
    # name -> argv; "{dir}" is replaced by the problem directory
    verifiers: dict[str, list[str]] = field(
        default_factory=lambda: {
            'verifyproblem': ['verifyproblem', '-j', '3', '{dir}'],
            'verifyproblem_llm': [str(HOME / '.local/bin/problemtools_llm/bin/verifyproblem.sh'), '{dir}', '-j', '3'],
        }
    )
    no_push: bool = False  # KFIX_NO_PUSH=1: push becomes `git push --dry-run`
    browser: str = ''  # command for `o` (render+open); '' = the system's default web browser
    pushed_label: str = 'ready for reinstall'  # added to the issue after a real push; '' = don't label
    lessons_file: Path = DATA_DIR / 'lessons.md'  # shared memory of Claude runs (kfix/lessons.py)
    auto_test_fix: bool = True  # when tests fail, give headless Claude one attempt to fix the errors
    review: bool = True  # semantic review of the commits by a second model, part of the test gate
    review_model: str | None = 'sonnet'
    review_concurrency: int = 3
    search_model: str | None = 'sonnet'  # `s` / `kfix search`: finds draft issues
    search_max_drafts: int = 20

    @property
    def jobs_dir(self) -> Path:
        return STATE_DIR / 'jobs'

    @property
    def logs_dir(self) -> Path:
        return STATE_DIR / 'logs'

    @property
    def render_dir(self) -> Path:
        return STATE_DIR / 'render'

    @property
    def baseline_dir(self) -> Path:
        return STATE_DIR / 'baseline'


def load() -> Config:
    cfg = Config()
    if CONFIG_FILE.is_file():
        data = tomllib.loads(CONFIG_FILE.read_text())
        for key, value in data.items():
            if not hasattr(cfg, key):
                raise SystemExit(f'{CONFIG_FILE}: unknown key {key!r}')
            if key in ('problems_dir', 'error_log', 'lessons_file'):
                value = Path(os.path.expanduser(value))
            setattr(cfg, key, value)
    if os.environ.get('KFIX_NO_PUSH') not in (None, '', '0'):
        cfg.no_push = True
    for d in (cfg.problems_dir, cfg.jobs_dir, cfg.logs_dir, cfg.render_dir, cfg.baseline_dir):
        d.mkdir(parents=True, exist_ok=True)
    from . import lessons
    lessons.ensure(cfg.lessons_file)
    return cfg
