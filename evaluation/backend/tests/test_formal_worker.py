from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock

from backend.evaluation_models import EvaluationConfig, EvaluationConflict
from backend.formal_worker import OfficialEvaluationStore, OfficialWorkerPolicy, DrainingWorkerPool


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = EvaluationConfig(case_set_version="hidden-v1", case_set_digest="a" * 64,
            runtime_image_digest="sha256:" + "b" * 64,
            validator_image_digest="sha256:" + "c" * 64,
            protocol_version="0.1", protocol_config_hash="d" * 64)
        self.store = OfficialEvaluationStore(self.root / "queue.sqlite3",
            competition_id="buildbench", configuration=self.config)
        with self.store._connect() as c:
            c.execute("""CREATE TABLE final_dispatch_outbox (
                competition_id TEXT, evaluation_id TEXT, state TEXT,
                submission_id TEXT, submission_sha256 TEXT, team_id TEXT)""")

    def evaluation(self, name="one", *, dispatch=True, state="dispatched", config=None):
        cfg = config or self.config
        record, _ = self.store.create(submission_id="submission-" + name, owner_id="team-" + name,
            idempotency_key="key-test-" + name, request_hash="e" * 64,
            submission_sha256="f" * 64, agent_name="Agent", agent_version="1",
            case_ids=("case-1", "case-2", "case-3"),
            case_set_version=cfg.case_set_version, case_set_digest=cfg.case_set_digest,
            runtime_image_digest=cfg.runtime_image_digest, validator_image_digest=cfg.validator_image_digest,
            protocol_version=cfg.protocol_version, protocol_config_hash=cfg.protocol_config_hash,
            feedback_policy="hidden")
        eid = record["evaluation_id"]
        self.store.transition(eid, expected_status="queued", target_status="preparing")
        self.store.transition(eid, expected_status="preparing", target_status="evaluating")
        if dispatch:
            with self.store._connect() as c:
                c.execute("INSERT INTO final_dispatch_outbox VALUES (?, ?, ?, ?, ?, ?)",
                    ("buildbench", eid, state, "submission-" + name, "f" * 64, "team-" + name))
        return eid

    def claim(self):
        return self.store.claim_case_run(worker_id="worker-1", lease_seconds=180)

    def test_unconfirmed_evaluation_is_never_claimed(self):
        self.evaluation(dispatch=False)
        self.assertIsNone(self.claim())
        self.assertEqual(self.store.list_by_status('evaluating'), [])

    def test_pending_outbox_is_never_claimed(self):
        self.evaluation(state="pending")
        self.assertIsNone(self.claim())

    def test_different_protocol_is_never_claimed(self):
        self.evaluation(config=replace(self.config, protocol_config_hash="0" * 64))
        self.assertIsNone(self.claim())
        self.assertEqual(self.store.list_by_status('evaluating'), [])

    def test_bad_sha_or_team_is_never_claimed(self):
        self.evaluation()
        with self.store._connect() as c:
            c.execute("UPDATE final_dispatch_outbox SET submission_sha256 = ?", ("0" * 64,))
        self.assertIsNone(self.claim())

    def test_claim_is_first_attempt_once(self):
        self.evaluation()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.claim(), range(12)))
        claimed = [r for r in results if r]
        self.assertEqual(len(claimed), 3)
        self.assertEqual(len({r["case_run_id"] for r in claimed}), 3)
        self.assertEqual({r["attempt_count"] for r in claimed}, {1})

    def test_claim_spreads_early_cases_across_confirmed_teams(self):
        first = self.evaluation("first")
        second = self.evaluation("second")
        with self.store._connect() as connection:
            connection.execute("UPDATE full_evaluations SET queued_at = ? WHERE evaluation_id = ?",
                               ("2000-01-01T00:00:00+00:00", first))
        claims = [self.claim(), self.claim()]
        self.assertEqual([(row["evaluation_id"], row["case_ordinal"]) for row in claims],
                         [(first, 1), (second, 1)])

    def test_expired_paid_attempt_is_not_reclaimed(self):
        eid = self.evaluation()
        with self.store._connect() as c:
            c.execute("UPDATE evaluation_case_runs SET status='agent_running', attempt_count=1, "
                "lease_until='2000-01-01T00:00:00+00:00' WHERE evaluation_id=?", (eid,))
        self.assertIsNone(self.claim())
        with self.assertRaises(EvaluationConflict):
            self.store.require_no_interrupted_attempts()

    def test_queued_retry_is_not_claimed(self):
        eid = self.evaluation()
        with self.store._connect() as c:
            c.execute("UPDATE evaluation_case_runs SET attempt_count=1 WHERE evaluation_id=?", (eid,))
        self.assertIsNone(self.claim())

    def test_zero_retry_profile_supports_more_than_two(self):
        OfficialWorkerPolicy(self.root, concurrency=16).validate()
        with self.assertRaises(ValueError):
            OfficialWorkerPolicy(self.root, infrastructure_retry_limit=1).validate()

    def pool(self, store=None, executor=None, *, evaluation_config=None):
        if executor is None:
            executor = Mock()
            executor.admission = None
        return DrainingWorkerPool(store=store or Mock(), executor=executor,
            config=OfficialWorkerPolicy(self.root, concurrency=1, poll_seconds=0.01,
                                        process_heartbeat_seconds=0.01),
            evaluation_config=evaluation_config)

    def test_shutdown_during_preparation_does_not_claim(self):
        store = Mock()
        pool = self.pool(store)
        pool.scheduler.maintain = Mock(side_effect=pool.request_shutdown)
        pool.scheduler.finalize_ready = Mock()
        self.assertFalse(pool.workers[0].run_once())
        store.claim_case_run.assert_not_called()

    def test_prestopped_pool_never_registers_online(self):
        store = Mock()
        pool = self.pool(store, evaluation_config=self.config)
        pool.request_shutdown()
        self.assertEqual(pool._start_process_heartbeat(), (None, None))
        store.register_worker.assert_not_called()

    def test_signal_handler_only_marks_stop_without_database_io(self):
        store = Mock()
        pool = self.pool(store)
        pool._registered = True
        pool.signal_shutdown(15, None)
        pool.signal_shutdown(2, None)
        self.assertTrue(pool.stop_event.is_set())
        store.stop_worker.assert_not_called()
        self.assertIsNone(pool._claim_next(worker_id='test', lease_seconds=180))
        store.claim_case_run.assert_not_called()
        store.stop_worker.assert_called_once_with(pool.instance_id)

    def test_nested_shutdown_does_not_reenter_registry_transaction(self):
        store = Mock()
        pool = self.pool(store)
        pool._registered = True
        store.stop_worker.side_effect = lambda *_: pool.request_shutdown()
        pool.request_shutdown()
        pool.request_shutdown()
        pool._stop_process_heartbeat(None, None)
        store.stop_worker.assert_called_once_with(pool.instance_id)

    def test_infrastructure_drain_blocks_claim_before_loop_returns(self):
        store, executor = Mock(), Mock()
        executor.admission.is_drained.return_value = True
        pool = self.pool(store, executor)
        self.assertIsNone(pool._claim_next(worker_id='test', lease_seconds=180))
        self.assertTrue(pool.stop_event.is_set())
        store.claim_case_run.assert_not_called()

    def test_draining_worker_does_not_reregister(self):
        store = Mock()
        pool = self.pool(store, evaluation_config=self.config)
        stop, thread = pool._start_process_heartbeat()
        try:
            pool.request_shutdown()
            registrations = store.register_worker.call_count
            store.heartbeat_worker.return_value = False
            time.sleep(0.04)
            self.assertEqual(store.register_worker.call_count, registrations)
            store.stop_worker.assert_called_with(pool.instance_id)
        finally:
            pool._stop_process_heartbeat(stop, thread)

    def test_shutdown_finishes_already_claimed_attempt_once(self):
        entered, release = threading.Event(), threading.Event()
        store = Mock()
        store.claim_case_run.return_value = {'case_run_id': 'case-run', 'evaluation_id': 'eval',
            'case_ordinal': 1, 'attempt_count': 1}
        store.get.return_value = {'evaluation_id': 'eval'}
        executor = Mock()
        executor.admission = None
        def execute(**kwargs):
            entered.set()
            self.assertTrue(release.wait(2))
            return {'status': 'failed'}
        executor.run.side_effect = execute
        pool = self.pool(store, executor)
        pool.scheduler.maintain = Mock()
        pool.scheduler.finalize_ready = Mock()
        worker = threading.Thread(target=pool._worker_loop, args=(pool.workers[0],))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            pool.request_shutdown()
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(store.claim_case_run.call_count, 1)
        self.assertEqual(executor.run.call_count, 1)
        self.assertEqual(store.complete_claim.call_count, 1)

if __name__ == "__main__":
    unittest.main()
