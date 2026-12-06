"""Rolling production consumer for accepted, immutable final submissions.

The existing lifecycle/store remain authoritative. This consumer never reclaims
an expired paid attempt and never retries a model/build automatically.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import threading

from backend.evaluation_models import EvaluationConflict, utc_now
from backend.evaluation_store import EvaluationStore
from backend.evaluation_worker import EvaluationWorkerPool, LOGGER


@dataclass(frozen=True)
class OfficialWorkerPolicy:
    output_root: Path
    concurrency: int = 16
    lease_seconds: int = 180
    heartbeat_seconds: int = 20
    poll_seconds: float = 2.0
    infrastructure_retry_limit: int = 0
    retry_backoff_seconds: int = 0
    process_heartbeat_seconds: int = 5
    validator_isolation: str = "constrained_container"

    def validate(self):
        if (type(self.concurrency) is not int or not 1 <= self.concurrency <= 32
                or not 0 < self.heartbeat_seconds < self.lease_seconds
                or self.poll_seconds <= 0 or self.process_heartbeat_seconds <= 0
                or self.infrastructure_retry_limit != 0 or self.retry_backoff_seconds != 0
                or self.validator_isolation != "constrained_container"):
            raise ValueError("Invalid accepted official worker policy")
        root = self.output_root
        if (not root.is_absolute() or root.is_symlink() or not root.is_dir()
                or any(p.is_symlink() for p in root.parents)):
            raise ValueError("Private physical worker output directory required")


class OfficialEvaluationStore(EvaluationStore):
    """Claim only this frozen protocol, after atomic final-confirm dispatch.

    The AS cr spelling retains the existing PostgreSQL adapter's FOR UPDATE
    SKIP LOCKED transform. A second CAS protects SQLite and unexpected races.
    """
    def __init__(self, database, *, competition_id, configuration):
        super().__init__(database)
        self.competition_id = competition_id
        self.configuration = configuration

    def _scope(self):
        c = self.configuration
        return (self.competition_id, c.case_set_version, c.case_set_digest,
                c.runtime_image_digest, c.validator_image_digest,
                c.protocol_version, c.protocol_config_hash)

    def list_by_status(self, *statuses):
        rows = super().list_by_status(*statuses)
        with self._connect() as connection:
            owned = {row['evaluation_id'] for row in connection.execute(
                "SELECT evaluation_id FROM final_dispatch_outbox "
                "WHERE competition_id = ? AND state = 'dispatched'", (self.competition_id,)).fetchall()}
        c = self.configuration
        expected = {'case_set_version': c.case_set_version, 'case_set_digest': c.case_set_digest,
            'runtime_image_digest': c.runtime_image_digest, 'validator_image_digest': c.validator_image_digest,
            'protocol_version': c.protocol_version, 'protocol_config_hash': c.protocol_config_hash,
            'feedback_policy': 'hidden', 'kind': 'official'}
        return [row for row in rows if row['evaluation_id'] in owned
                and all(row[key] == value for key, value in expected.items())]

    def claim_case_run(self, *, worker_id, lease_seconds):
        if not worker_id or lease_seconds <= 0:
            raise EvaluationConflict("Explicit worker and positive lease required")
        now = utc_now()
        with self._transaction() as connection:
            row = connection.execute("""
                SELECT cr.* FROM evaluation_case_runs AS cr
                JOIN full_evaluations AS evaluation
                  ON evaluation.evaluation_id = cr.evaluation_id
                JOIN final_dispatch_outbox AS dispatch
                  ON dispatch.evaluation_id = evaluation.evaluation_id
                WHERE dispatch.competition_id = ?
                  AND dispatch.state = 'dispatched'
                  AND evaluation.case_set_version = ?
                  AND evaluation.case_set_digest = ?
                  AND evaluation.runtime_image_digest = ?
                  AND evaluation.validator_image_digest = ?
                  AND evaluation.protocol_version = ?
                  AND evaluation.protocol_config_hash = ?
                  AND evaluation.feedback_policy = 'hidden'
                  AND evaluation.kind = 'official'
                  AND dispatch.submission_id = evaluation.submission_id
                  AND dispatch.submission_sha256 = evaluation.submission_sha256
                  AND dispatch.team_id = evaluation.owner_id
                  AND evaluation.status = 'evaluating'
                  AND cr.status = 'queued' AND cr.attempt_count = 0
                  AND cr.retry_after IS NULL
                ORDER BY cr.case_ordinal, evaluation.queued_at, evaluation.evaluation_id
                LIMIT 1
                """, self._scope()).fetchone()
            if row is None:
                return None
            changed = connection.execute("""
                UPDATE evaluation_case_runs
                SET status = 'agent_running', attempt_count = 1,
                    lease_owner = ?, lease_until = ?, heartbeat_at = ?,
                    started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE case_run_id = ? AND status = 'queued'
                  AND attempt_count = 0 AND retry_after IS NULL
                """, (worker_id, self._future_timestamp(lease_seconds), now,
                      now, now, row["case_run_id"]))
            if changed.rowcount != 1:
                return None
            self._refresh_progress(connection, str(row["evaluation_id"]), now)
            result = connection.execute("SELECT * FROM evaluation_case_runs WHERE case_run_id = ?",
                                        (row["case_run_id"],)).fetchone()
        return dict(result)

    def require_no_interrupted_attempts(self):
        c = self.configuration
        with self._connect() as connection:
            row = connection.execute("""
                SELECT COUNT(*) AS interrupted FROM evaluation_case_runs AS cr
                JOIN full_evaluations AS e ON e.evaluation_id = cr.evaluation_id
                WHERE e.case_set_digest = ? AND e.protocol_config_hash = ?
                  AND cr.status IN ('agent_running', 'canonicalizing', 'final_validating')
                """, (c.case_set_digest, c.protocol_config_hash)).fetchone()
        if row["interrupted"]:
            raise EvaluationConflict("Interrupted paid attempts require organizer reconciliation; no automatic replay")


class DrainingWorkerPool(EvaluationWorkerPool):
    """Stop taking new Cases on shutdown; let claimed attempts finish once."""
    def __init__(self, *, stop_event=None, **kwargs):
        self.stop_event = stop_event or threading.Event()
        self._claim_lock = threading.RLock()
        self._registered = False
        super().__init__(**kwargs, claim_next=self._claim_next)

    def _claim_next(self, **kwargs):
        # Preparation can take minutes. Serialize its later claim with shutdown,
        # without holding this lock while the actual Agent/build runs.
        with self._claim_lock:
            admission = getattr(self.executor, 'admission', None)
            if self.stop_event.is_set() or (admission is not None and admission.is_drained()):
                self.request_shutdown()
                return None
            return self.store.claim_case_run(**kwargs)

    def request_shutdown(self):
        with self._claim_lock:
            self.stop_event.set()
            if self._registered:
                self._registered = False
                try:
                    self.store.stop_worker(self.instance_id)
                except Exception:
                    LOGGER.exception('Failed to withdraw draining formal worker readiness')

    def signal_shutdown(self, *_):
        # Python can re-enter signal handlers during database I/O.
        self.stop_event.set()

    def _stop_process_heartbeat(self, stop, thread):
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=max(self.config.process_heartbeat_seconds * 2, 1))
        self.request_shutdown()

    def _start_process_heartbeat(self):
        if self.evaluation_config is None:
            return None, None
        evaluation = self.evaluation_config
        registration = {'worker_id': self.instance_id, 'concurrency': self.config.concurrency,
            'case_set_version': evaluation.case_set_version, 'case_set_digest': evaluation.case_set_digest,
            'runtime_image_digest': evaluation.runtime_image_digest,
            'validator_image_digest': evaluation.validator_image_digest,
            'protocol_version': evaluation.protocol_version, 'protocol_config_hash': evaluation.protocol_config_hash,
            'isolation_mode': self.config.validator_isolation}

        def publish(*, initial=False):
            with self._claim_lock:
                admission = getattr(self.executor, 'admission', None)
                if self.stop_event.is_set() or (admission is not None and admission.is_drained()):
                    self.request_shutdown()
                    return False
                if initial or not self.store.heartbeat_worker(self.instance_id):
                    self.store.register_worker(**registration)
                    self._registered = True
                return True

        if not publish(initial=True):
            return None, None
        stop = threading.Event()

        def heartbeat_loop():
            while not stop.wait(self.config.process_heartbeat_seconds):
                try:
                    if not publish():
                        return
                except Exception:
                    LOGGER.exception('Formal worker process heartbeat failed')

        thread = threading.Thread(target=heartbeat_loop,
            name=self.instance_id + '-process-heartbeat', daemon=True)
        thread.start()
        return stop, thread

    def _worker_loop(self, worker):
        while not self.stop_event.is_set():
            try:
                if not worker.run_once():
                    self.stop_event.wait(self.config.poll_seconds)
                # A cleanup/integrity failure drains the runtime globally.
                # Do not continue claiming the rest of a paid evaluation.
                admission = getattr(self.executor, "admission", None)
                if admission is not None and admission.is_drained():
                    self.request_shutdown()
            except Exception:
                self.request_shutdown()
                raise

    def run_forever(self):
        stop_heartbeat, thread = self._start_process_heartbeat()
        try:
            with ThreadPoolExecutor(max_workers=len(self.workers), thread_name_prefix="bb-formal") as pool:
                futures = [pool.submit(self._worker_loop, worker) for worker in self.workers]
                for future in futures:
                    future.result()
        finally:
            self._stop_process_heartbeat(stop_heartbeat, thread)
