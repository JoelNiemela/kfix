"""Async subprocess helper: stream merged stdout/stderr line by line to a log + callback."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import time
from collections.abc import Callable
from pathlib import Path


class ProcResult:
    def __init__(self, returncode: int, output: str):
        self.returncode = returncode
        self.output = output

    @property
    def ok(self) -> bool:
        return self.returncode == 0


async def run(
    cmd: list[str],
    cwd: Path | None = None,
    log_file: Path | None = None,
    on_line: Callable[[str], None] | None = None,
    env: dict | None = None,
    stdin_devnull: bool = True,
    on_start: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> ProcResult:
    """on_start gets the process, which runs in its own process group (so it and its children can be
    stopped together with `terminate_group`)."""
    full_env = dict(os.environ)
    full_env.setdefault('COLUMNS', '200')
    if env:
        full_env.update(env)
    header = f'$ {shlex.join(cmd)}' + (f'   (in {cwd})' if cwd else '')
    if on_line:
        on_line(header)
    lines: list[str] = []
    t0 = time.monotonic()
    logf = open(log_file, 'a', encoding='utf-8') if log_file else None
    try:
        if logf:
            logf.write(f'\n[{time.strftime("%F %T")}] {header}\n')
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd, env=full_env,
            stdin=asyncio.subprocess.DEVNULL if stdin_devnull else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            limit=16 * 1024 * 1024,
            start_new_session=on_start is not None,
        )
        if on_start:
            on_start(proc)
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode('utf-8', errors='replace').rstrip('\n')
            lines.append(line)
            if logf:  # elapsed time per line, to see where a long run spends it (the TUI log has none)
                logf.write(f'[+{time.monotonic() - t0:7.1f}s] {line}\n')
                logf.flush()
            if on_line:
                on_line(line)
        rc = await proc.wait()
        if logf:
            logf.write(f'[exit {rc} after {time.monotonic() - t0:.1f}s]\n')
    except FileNotFoundError as e:
        rc = 127
        msg = f'command not found: {e.filename}'
        lines.append(msg)
        if on_line:
            on_line(msg)
    finally:
        if logf:
            logf.close()
    return ProcResult(rc, '\n'.join(lines))


async def terminate_group(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    """SIGTERM the process group started by `run(on_start=...)`, SIGKILL it after `grace` seconds."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            await asyncio.wait_for(proc.wait(), grace)
            return
        except asyncio.TimeoutError:
            pass


async def git(args: list[str], cwd: Path, log_file: Path | None = None, on_line=None) -> ProcResult:
    return await run(['git', *args], cwd=cwd, log_file=log_file, on_line=on_line)


async def capture(cmd: list[str], cwd: Path | None = None) -> ProcResult:
    """Run quietly and return the output (for git diff/status etc.)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    text = out.decode('utf-8', errors='replace')
    if proc.returncode != 0 and err:
        text += err.decode('utf-8', errors='replace')
    return ProcResult(proc.returncode, text)
