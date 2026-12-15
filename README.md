# kfix

Single-terminal pipeline for fixing issues in `kattis-problems/*` repositories, several problems at a time.

```
(draft →) new → cloning → fixing → review → committing → testing → pushing → done
                  ↑         │                     │
                  └ feedback/edit ┘      failed (any stage) → R to retry
```

## Setup

```sh
sudo pacman -S python-textual            # TUI
sudo pacman -S mono gcc-go ghc ocaml fpc swi-prolog pypy   # judge toolchains (zero-error gate)
kfix doctor                              # lists anything still missing
```

`bin/kfix` is symlinked to `~/.local/bin/kfix`. Arch ships Node.js as `node`, so
`~/.config/problemtools/languages.yaml` overrides problemtools' `nodejs` commands
(both `verifyproblem` and `problemtools_llm` read that file).

## Use

```sh
kfix add 355 349 xorsist     # issue numbers, issue URLs or problem ids (a problem id finds its open issue)
kfix add 349 diffrun         # issue whose title lacks the "problemid:" prefix
kfix                         # the TUI (also picks up jobs added from another shell)
kfix search "punctuation issues in statements on open.kattis.com"   # finds issues → DRAFT jobs
kfix list | kfix doctor | kfix drop <problem>
KFIX_NO_PUSH=1 kfix          # dry run: push becomes `git push --dry-run`
```

Problems are cloned to `~/problems/.kfix-problems/<id>` (`problems_dir`), apart from your own clones in
`~/problems/<id>`; an existing clean clone there is pulled,
an existing dirty clone is kept as is (its changes go straight to review).

### Keys (only the ones that apply to the selected job are shown)

| key | stage | action |
|---|---|---|
| `a` | any | add issues / problems |
| `s` | any | search for issues (asks what to look for): the search is a job of its own, and each finding becomes a draft job |
| `c` | fixing, review, failed | headless Claude fix (`claude -p`, runs in parallel; output in the Log tab) |
| `C` | fixing, review, failed | interactive Claude in the problem dir (suspends the TUI) |
| `i` | claude (running or queued), searching | interrupt headless Claude, or stop a search (asks first; its drafts are kept). What it changed so far goes to review; `f` resumes its session |
| `e` | fixing, review, failed | open `$EDITOR` on `problem_statement/problem*.tex` (on a draft: edit its title, description and labels) |
| `r` | fixing, failed | done editing elsewhere → review |
| `f` | fixing, review, failed | feedback to Claude (resumes its session) |
| `y` | draft | file the draft issue — only after a confirmation that shows its exact title, labels and body — then clone and start headless Claude |
| `y` | review | approve: commit (amends kfix's own unpushed commit), run both verifiers, push |
| `m` | review | edit the commit message (Enter saves, Esc leaves) |
| `o` | any (cloned) | render HTML + PDF of the working tree and open both in the default web browser (`browser` in the config to choose another) |
| `z` | any | toggle diff focus mode (trim long unchanged context) |
| `x` | fixing, review, failed | discard all local changes (`reset --hard` to the starting commit + `clean -fd`) |
| `R` | failed | retry the failed stage |
| `p` | failed at testing, or in review after Claude's attempt at the test errors; every test error pre-existing and/or the review objected | push the tested commit(s) anyway (asks first; never automatic). Changes made since that commit (Claude's attempt) are discarded |
| `d` | any | drop the job (clone is kept) |

### Draft issues (search)

`s` (or `kfix search "<what to look for>"` in another shell) runs a headless Claude (`search_model`,
default Sonnet) that reads statements on open.kattis.com and the issue tracker. It can't change files or
write to GitHub: its tools are read-only (`curl`, `gh issue list/view`). Each finding it verifies becomes
a job in the **draft** stage as soon as it's found, in the issue-list format (title `<problemid>: …`, a
quoted context). Findings already in an open issue, or for a problem with an active job, are skipped; at
most `search_max_drafts` (20) per search.

The search itself is a job, `search-<date>-<time>`: its row shows how many drafts it has found, its Log
tab shows Claude's output, the Issue tab lists the drafts, `i` stops it (drafts found so far are kept),
`R` reruns a failed one and `d` removes it. Several searches can run at once. A search started with
`kfix search` in another shell shows up too; stop that one with Ctrl-C there.

**Nothing is filed without you.** On a draft: `e` edits it, `d` rejects it, `y` shows exactly what would
be filed and files it to the issue tracker only if you answer `y` again. Then the job continues as if
you had added the new issue: clone, and headless Claude starts on the fix.

### Diff tab

Removed/added line pairs are diffed word by word and then character by character, so a
one-letter typo in a 500-character paragraph shows as one highlighted letter. Changed
whitespace is shown as `·`/`→`. Focus mode (`z`) elides unchanged text more than 60
characters from a change. Outside the TUI: `git diff --word-diff=color --word-diff-regex=.`

### Commit messages

First match wins: what you typed (`m`) → `Fix typo in problem statement: "X" to "Y"` when the
whole change is one word-level replacement in a statement → Claude's `COMMIT:` line → `Fix <issue title>`.

### Test gate

`verifyproblem -j 3` and `problemtools_llm/bin/verifyproblem.sh -j 3` run in parallel and must both report
**0 errors** (warnings are fine). On failure kfix also runs the failing verifier on
`origin/main` in a temporary worktree and tags each error `[pre-existing]` or `[NEW]`
(diagnostic only — the gate stays zero errors). Missing compilers are flagged with a
`kfix doctor` hint.

If a job failed testing and **every** error is `[pre-existing]`, `p` pushes it anyway after a
confirmation. This is never done automatically, and is not offered when any error is new, could
not be parsed, or a toolchain is missing.

**One automatic Claude attempt.** The first time a job fails testing (with parsed errors and a clean
working tree), kfix hands the errors, tagged `[pre-existing]`/`[NEW]`, to headless Claude, resuming
its session if there is one. Claude may only fix those errors, and only non-destructively: it can
correct the fix, or repair broken or outdated package parts (e.g. rename a Python 2 `.py` to `.py2`,
fix a validator's syntax, update an outdated config key). It must not delete or regenerate data,
change answers, delete submissions or weaken validators. Anything bigger is left for you, with an
explanation. Its changes go to review as usual and become a **commit of their own** on top of the fix
(the review diff shows only them, and the message field is for that commit), so the fix keeps its message.
Only when Claude corrected the fix itself does it answer `AMEND:` instead of `COMMIT:`, and `y` then
amends the fix's commit. Either way `y` tests again. A second test failure is final. If Claude changes nothing, the job fails at testing with Claude's explanation.
The attempt resets on discard (`x`). Turn it off with `auto_test_fix = false`.

**Semantic review.** The verifiers only show that the package isn't broken. Alongside them, a second
model (`review_model`, default Sonnet) reads the issue and the commits to be pushed (`git log -p`), and
checks that every point of the issue is done, that the change is correct (e.g. a bound against the input
validator, the same fix in every language, LaTeX that renders), that nothing unrelated or destructive
changed, and that each commit message describes its commit. It answers `OK`, `PROBLEM`, `INCOMPLETE` or
`MESSAGE`; anything but `OK`, or a review that didn't finish, stops the push (Error and Tests tabs,
`review.log`). Then `r` → review to change the fix or its message, `R` to test and review again, or `p` to
push anyway. An `OK` for the same commit is reused on `R`. It costs about $0.05–0.15 per review and runs
outside the `test_concurrency` slots (`review_concurrency`, default 3). Turn it off with `review = false`.

**Parallel testing.** `test_concurrency` (default 2) is how many verifier runs, baseline checks
included, go at once over all jobs. A job's two verifiers run side by side, and other jobs' runs
take the free slots. Each run also uses `-j 3`, so on an 8-core machine 2–3 is sensible. Too many
can make slow submissions time out and turn into spurious errors.

### Lessons (shared memory between Claude runs)

`~/.local/share/kfix/lessons.md` (`lessons_file`) holds general lessons, one `- ` bullet each, and
every Claude prompt includes them. A headless Claude adds one by putting a `LESSON: …` line in its
reply; kfix appends it with the date and problem id, skipping duplicates, and logs it. An interactive
Claude appends the bullet itself (the file's folder is added with `--add-dir`). The file is created
with a Python 2 `.py` → `.py2` lesson. Edit or prune it by hand whenever you like.

### Failures

Red row + Error tab + terminal bell + `notify-send`, and a line in `~/problems/kfix-errors.log`.

## Files

- State: `~/.local/state/kfix/jobs/<problem>.json` (survives restarts; running stages become
  "interrupted", retry with `R`)
- Logs: `~/.local/state/kfix/logs/<problem>/{clone,claude-stream,git,verifyproblem,verifyproblem_llm,…}.log`
  (each line is prefixed with the seconds since its command started, so slow phases stand out)
- Renders: `~/.local/state/kfix/render/<problem>/`
- Config (optional): `~/.config/kfix/config.toml`, e.g.

  ```toml
  claude_concurrency = 3
  test_concurrency = 2   # verifier runs at once, over all jobs
  claude_model = "opus"
  problems_dir = "~/problems/.kfix-problems"   # where kfix clones problems (the default)
  focus_context = 80
  ```

kfix reads GitHub issues (`gh issue view` / `gh issue list`). It writes only twice: it adds the label
`ready for reinstall` to the issue after a real push (not in a dry run; `pushed_label` in the config, empty
to turn off), and it files a draft issue when you accept it and confirm. It never comments on or closes issues.

## Tests

```sh
python -m pytest tests
```
