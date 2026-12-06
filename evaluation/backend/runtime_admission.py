"""Single-process, rolling admission. No queue ownership or paid retry logic."""
from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shutil
import threading
import time

GIB = 1024**3


class AdmissionError(RuntimeError):
    """Capacity/preflight error before invoking a paid Agent attempt."""


@dataclass(frozen=True)
class Demand:
    cpus: int
    memory_bytes: int
    disk_bytes: int

    def validate(self):
        if any(type(x) is not int or x <= 0 for x in (
                self.cpus, self.memory_bytes, self.disk_bytes)):
            raise ValueError('Explicit positive resource demand required')


@dataclass(frozen=True)
class HostResources:
    cpus: float
    memory_total: int
    memory_available: int
    disk_free: int
    load_one: float


@dataclass(frozen=True)
class AdmissionPolicy:
    max_concurrency: int = 16
    cpu_budget: int = 96
    memory_budget: int = 192 * GIB
    disk_budget: int = 512 * GIB
    reserve_cpus: int = 8
    reserve_memory: int = 32 * GIB
    reserve_disk: int = 64 * GIB
    max_load_per_cpu: float = 1.0
    poll_seconds: float = 1.0
    wait_seconds: float = 1800.0

    def validate(self):
        if type(self.max_concurrency) is not int or not 1 <= self.max_concurrency <= 128:
            raise ValueError('Concurrency must be explicitly bounded in 1..128')
        for name in ('cpu_budget', 'memory_budget', 'disk_budget'):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError('Positive admission budgets required')
        for name in ('reserve_cpus', 'reserve_memory', 'reserve_disk'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError('Nonnegative server reserves required')
        for name in ('max_load_per_cpu', 'poll_seconds', 'wait_seconds'):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError('Finite positive sampling policy required')


class LinuxResources:
    """Host-only sampler. Explicitly refuses nested/cgroup-v1 deployment.

    Parent must mount the full unified cgroup hierarchy, not a misleading
    namespace root. Ancestor CPU/memory quotas and cpusets all constrain use.
    """
    def __init__(self, output_root: Path):
        self.output_root = output_root

    def __call__(self):
        if os.name != 'posix' or not Path('/proc/meminfo').is_file():
            raise AdmissionError('Linux host resource sampling is required')
        rows = [line.split(':', 2) for line in Path('/proc/self/cgroup').read_text().splitlines()]
        if len(rows) != 1 or rows[0][:2] != ['0', '']:
            raise AdmissionError('Only accepted unified cgroup-v2 hosts are supported')
        cgroup_root = Path('/sys/fs/cgroup')
        group = cgroup_root / rows[0][2].lstrip('/')
        if ('..' in group.parts or not (cgroup_root / 'cgroup.controllers').is_file()
                or not group.is_dir()):
            raise AdmissionError('Full host cgroup hierarchy is unavailable')
        cpus = float(len(os.sched_getaffinity(0)))
        memory = {}
        for line in Path('/proc/meminfo').read_text().splitlines():
            key, value = line.split(':', 1)
            memory[key] = int(value.strip().split()[0]) * 1024
        total, available = memory['MemTotal'], memory['MemAvailable']
        for ancestor in (group, *group.parents):
            if not ancestor.is_relative_to(cgroup_root):
                break
            # The actual unified hierarchy root need not have resource knobs.
            # Missing knobs anywhere below it are not silently accepted.
            for filename in ('cpu.max', 'memory.max'):
                if not (ancestor / filename).is_file() and ancestor != cgroup_root:
                    raise AdmissionError('Cgroup controller limits unavailable')
            if (ancestor / 'cpu.max').is_file():
                quota, period = (ancestor / 'cpu.max').read_text().split()
                if quota != 'max':
                    cpus = min(cpus, int(quota) / int(period))
            if (ancestor / 'memory.max').is_file():
                maximum = (ancestor / 'memory.max').read_text().strip()
                if maximum != 'max':
                    bound = int(maximum)
                    used = int((ancestor / 'memory.current').read_text())
                    total, available = min(total, bound), min(available, max(0, bound - used))
        return HostResources(cpus, total, available,
                             shutil.disk_usage(self.output_root).free, os.getloadavg()[0])


class AdmissionController:
    """One controller for ALL worker threads on one accepted host.

    Static reservations protect simultaneous peak use; live free-memory,
    disk and load checks pause starts without killing active work. Memory and
    disk checks conservatively also reserve active jobs' full declared peaks.
    This can underfill slots; it never implies a benchmarked optimal setting.
    """
    def __init__(self, policy: AdmissionPolicy, sampler):
        policy.validate()
        self.policy, self.sampler = policy, sampler
        self._lock = threading.Condition()
        self._active = {}
        self._stopped = False

    def _reason(self, demand):
        demand.validate()
        p, sample = self.policy, self.sampler()
        if (sample.cpus <= 0 or sample.memory_total <= 0 or sample.memory_available < 0
                or sample.disk_free < 0 or not math.isfinite(sample.load_one)):
            raise AdmissionError('Invalid live resource sample')
        used = Demand(sum(x.cpus for x in self._active.values()),
                      sum(x.memory_bytes for x in self._active.values()),
                      sum(x.disk_bytes for x in self._active.values()))
        cpu_cap = min(p.cpu_budget, max(0, sample.cpus - p.reserve_cpus))
        mem_cap = min(p.memory_budget, max(0, sample.memory_total - p.reserve_memory))
        if demand.cpus > cpu_cap or demand.memory_bytes > mem_cap or demand.disk_bytes > p.disk_budget:
            raise AdmissionError('Case demand cannot fit accepted node budgets')
        if len(self._active) >= p.max_concurrency:
            return 'concurrency'
        if used.cpus + demand.cpus > cpu_cap:
            return 'cpu_reservation'
        if used.memory_bytes + demand.memory_bytes > mem_cap:
            return 'memory_reservation'
        if sample.memory_available < used.memory_bytes + demand.memory_bytes + p.reserve_memory:
            return 'memory_pressure'
        if used.disk_bytes + demand.disk_bytes > p.disk_budget:
            return 'disk_reservation'
        if sample.disk_free < used.disk_bytes + demand.disk_bytes + p.reserve_disk:
            return 'disk_pressure'
        if sample.load_one >= sample.cpus * p.max_load_per_cpu:
            return 'cpu_pressure'
        return None

    def try_reserve(self, key, demand):
        with self._lock:
            if self._stopped:
                raise AdmissionError('Admission drained; operator review required')
            if key in self._active:
                raise AdmissionError('Attempt already has a resource reservation')
            reason = self._reason(demand)
            if reason is None:
                self._active[key] = demand
            return reason

    def release(self, key):
        with self._lock:
            if key not in self._active:
                raise AdmissionError('Unknown reservation release')
            del self._active[key]
            self._lock.notify_all()

    def drain(self):
        with self._lock:
            self._stopped = True
            self._lock.notify_all()

    def is_drained(self):
        """Public supervisor check; a draining controller never resumes itself."""
        with self._lock:
            return self._stopped

    @contextmanager
    def reserve(self, key, demand):
        started = time.monotonic()
        while self.try_reserve(key, demand) is not None:
            if time.monotonic() - started >= self.policy.wait_seconds:
                raise AdmissionError('Capacity wait expired before any paid execution')
            with self._lock:
                self._lock.wait(self.policy.poll_seconds)
        try:
            yield round(time.monotonic() - started, 3)
        finally:
            self.release(key)


def run_rolling(jobs, *, controller, key, demand, execute):
    """Optional bounded local pump; does NOT claim/retry database rows.

    Yields (job, value, exception). Caller must persist each terminal result.
    Sliding backfill is FIRST_COMPLETED, never batches of N. Only unstarted
    jobs wait for resource pressure; execution exceptions are returned once.
    """
    iterator = iter(jobs)
    pending, active, seen = deque(), {}, set()
    exhausted = False
    try:
        with ThreadPoolExecutor(max_workers=controller.policy.max_concurrency) as pool:
            while active or pending or not exhausted:
                while not exhausted and len(pending) + len(active) < controller.policy.max_concurrency:
                    try:
                        job = next(iterator)
                    except StopIteration:
                        exhausted = True
                        break
                    ident = key(job)
                    if ident in seen:
                        raise AdmissionError('Duplicate attempt in local rolling pump')
                    seen.add(ident)
                    pending.append((job, ident, time.monotonic()))
                for _ in range(len(pending)):
                    job, ident, since = pending.popleft()
                    if controller.try_reserve(ident, demand(job)) is not None:
                        if time.monotonic() - since >= controller.policy.wait_seconds:
                            raise AdmissionError('Pending resource wait expired; nothing retried')
                        pending.append((job, ident, since))
                        continue
                    try:
                        future = pool.submit(execute, job)
                    except BaseException:
                        controller.release(ident)
                        raise
                    active[future] = (job, ident)
                if not active:
                    time.sleep(controller.policy.poll_seconds)
                    continue
                done, _ = wait(active, timeout=controller.policy.poll_seconds, return_when=FIRST_COMPLETED)
                for future in done:
                    job, ident = active.pop(future)
                    controller.release(ident)
                    try:
                        value = future.result()
                    except Exception as error:
                        yield job, None, error
                    else:
                        yield job, value, None
    finally:
        # The pool waits for running work on interruption; no blind resubmit.
        for _, ident in active.values():
            controller.release(ident)
