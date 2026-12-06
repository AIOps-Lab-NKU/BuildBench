"""Organizer-only Smoke deadlines. Queue wait is outside the overall clock."""
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import time

MODEL_SECONDS = 600
BRIDGE_SECONDS = 610
SDK_SECONDS = 620
AGENT_SECONDS = 1200
BUILD_SECONDS = 900
SMOKE_SECONDS = 3600
TOKEN_TTL_SECONDS = 1320
CHANNEL_SETUP_SECONDS = 45


class SmokeTimeout(TimeoutError):
    def __init__(self, phase, seconds):
        super().__init__(phase + ' time limit exceeded')
        self.phase, self.seconds = phase, seconds


def deadline(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError('Invalid organizer deadline')
    return value


def entry_deadline(path, *, seconds=AGENT_SECONDS, now=None):
    """Startup records entry time on the same kernel monotonic clock as the host."""
    now = time.monotonic() if now is None else now
    try:
        value = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    started = deadline(value['agent_started_monotonic'])
    if started > now + 1:
        raise ValueError('Invalid Agent start time')
    return started + seconds


def terminate_group(process):
    # Only the new process session created by run_bounded, never a shared shell.
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        pass
    # The parent may have exited while a descendant ignored SIGTERM.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=3)


def run_bounded(command, *, seconds, phase, overall_deadline=None, **kwargs):
    started = time.monotonic()
    expires = started + seconds
    limited_by = phase
    if overall_deadline is not None and deadline(overall_deadline) <= expires:
        expires, limited_by = overall_deadline, 'smoke'
    if expires <= started:
        raise SmokeTimeout(limited_by, seconds)
    process = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        process.wait(timeout=max(.001, expires-time.monotonic()))
        return subprocess.CompletedProcess(command, process.returncode)
    except subprocess.TimeoutExpired:
        terminate_group(process)
        raise SmokeTimeout(limited_by, seconds) from None
    except BaseException:
        terminate_group(process)
        raise
