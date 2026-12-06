"""Uniform formal model scheduling and organizer-side failure classification."""
from __future__ import annotations

import json
from pathlib import Path
import stat
import threading
import time

from backend.evaluation_runner import AgentExecution
from backend.formal_model import FormalModelAgentExecutor, FormalModelInfrastructureError


class ModelInfrastructureError(RuntimeError):
    pass


def load_audit(path: Path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not 0 < info.st_size <= 2 * 1024**2):
            raise ModelInfrastructureError("Official model execution audit is unavailable")
        audit = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ModelInfrastructureError("Official model execution audit is unreadable") from None
    if (not isinstance(audit, dict) or not isinstance(audit.get("ledger", []), list)
            or any(not isinstance(row, dict) for row in audit.get("ledger", []))):
        raise ModelInfrastructureError("Official model execution audit is invalid")
    return audit


def organizer_model_failure(audit):
    if any(audit.get(name) is not True for name in (
            "task_credential_revoked", "disposable_container_removed", "model_runtime_removed")):
        return "Official model sandbox cleanup requires organizer review"
    for row in audit.get("ledger", []):
        status = row.get("upstream_http_status")
        if status in (401, 403, 408, 429) or isinstance(status, int) and status >= 500:
            return "Official model service request failed; not a participant repair result"
        if row.get("outcome") != "completed" and status is None:
            return "Official model request transport/usage requires organizer review"
        # A timeout must not hide an otherwise successful provider response's
        # missing usage. Invalid participant requests remain Agent errors.
        if status == 200 and not row.get("usage_complete"):
            return "Official model response usage could not be verified"
    if audit.get("timeout_phase") == "model_access_setup":
        return "Official model access could not be prepared"
    return None


class ScheduledModelExecutor:
    """Limit whole Agent sessions, not individual or total provider requests.

    Waiting is not Agent runtime. Keep admission until host audit classification
    finishes, so a failed audit trips the circuit before another waiter starts.
    A qualified hybrid Agent still needs no paid call on each formal Case.
    """
    def __init__(self, executor, slots, *, interrupted=None, trip=None):
        self.executor, self.slots = executor, slots
        self.interrupted, self.trip = interrupted or threading.Event(), trip or (lambda: None)

    def run(self, **kwargs):
        with self.slots:
            if self.interrupted.is_set():
                raise ModelInfrastructureError("Official model admission is paused before any new session")
            started = time.monotonic()
            try:
                try:
                    result = self.executor.run(**kwargs)
                except FormalModelInfrastructureError:
                    audit = load_audit(kwargs["log_path"].parent / "model-access.json")
                    rows = audit.get("ledger", [])
                    if (not organizer_model_failure(audit) and rows
                            and audit.get("ready_before_agent_entrypoint") is True
                            and all(r.get("upstream_http_status") in (400, 404, 405, 413, 415, 422) for r in rows)):
                        return AgentExecution("agent_error", 1, int(time.monotonic() - started),
                            message="Agent sent an unsupported official model request; inspect the private model audit.")
                    raise
                audit = load_audit(kwargs["log_path"].parent / "model-access.json")
                problem = organizer_model_failure(audit)
                if problem:
                    raise ModelInfrastructureError(problem)
                return result
            except Exception:
                # Includes unreadable/invalid audits in BOTH return paths.
                # No waiter may enter before this shared circuit is tripped.
                self.trip()
                raise


def model_factory(*, concurrency=4, on_infrastructure=None):
    if type(concurrency) is not int or not 1 <= concurrency <= 16:
        raise ValueError("Explicit bounded official model session concurrency required")
    slots = threading.BoundedSemaphore(concurrency)
    interrupted = threading.Event()
    def trip():
        interrupted.set()
        if on_infrastructure is not None:
            on_infrastructure()
    def create(*args, **kwargs):
        return ScheduledModelExecutor(FormalModelAgentExecutor(*args, **kwargs), slots,
            interrupted=interrupted, trip=trip)
    return create
