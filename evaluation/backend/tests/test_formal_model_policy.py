from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from backend.evaluation_runner import AgentExecution
from backend.formal_model import FormalModelInfrastructureError
from backend.formal_model_policy import ScheduledModelExecutor, ModelInfrastructureError, organizer_model_failure


def audit(**kwargs):
    return dict(task_credential_revoked=True, disposable_container_removed=True,
                model_runtime_removed=True, ready_before_agent_entrypoint=True,
                status='succeeded', ledger=[], actual_provider_request_count=0, **kwargs)


class ModelPolicyTests(unittest.TestCase):
    def test_supplier_errors_are_not_scored_as_repair_errors(self):
        for status in (401, 403, 408, 429, 500, 503):
            with self.subTest(status=status):
                a = audit()
                a['ledger'] = [{'upstream_http_status': status, 'outcome': 'failed'}]
                self.assertIsNotNone(organizer_model_failure(a))

    def test_successful_zero_call_session_is_not_penalized(self):
        self.assertIsNone(organizer_model_failure(audit()))

    def test_missing_provider_usage_is_infrastructure_even_on_agent_timeout(self):
        a = audit()
        a.update(status='failed', timeout_phase='agent_execution', actual_provider_request_count=1,
                 ledger=[{'upstream_http_status': 200, 'outcome': 'completed', 'usage_complete': False}])
        self.assertIsNotNone(organizer_model_failure(a))

    def test_complete_provider_usage_does_not_turn_agent_timeout_into_infrastructure(self):
        a = audit()
        a.update(status='failed', timeout_phase='agent_execution', actual_provider_request_count=1,
                 ledger=[{'upstream_http_status': 200, 'outcome': 'completed', 'usage_complete': True}])
        self.assertIsNone(organizer_model_failure(a))

    def test_uncertain_cleanup_is_a_platform_issue(self):
        a = audit()
        a['task_credential_revoked'] = False
        self.assertIsNotNone(organizer_model_failure(a))

    def test_slot_limit_is_global_and_rolling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mutex, counts, maximum = threading.Lock(), [0], [0]
            class Executor:
                def run(self, **kwargs):
                    with mutex:
                        counts[0] += 1
                        maximum[0] = max(maximum[0], counts[0])
                    time.sleep(.02)
                    (kwargs['log_path'].parent / 'model-access.json').write_text(json.dumps(audit()))
                    with mutex:
                        counts[0] -= 1
                    return AgentExecution('completed', 0, 0)
            shared = threading.BoundedSemaphore(2)
            def run(index):
                path = root / str(index)
                path.mkdir()
                return ScheduledModelExecutor(Executor(), shared).run(log_path=path / 'agent.log')
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(run, range(12)))
            self.assertEqual(maximum[0], 2)
            self.assertEqual(len(results), 12)

    def test_bad_participant_request_remains_an_agent_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a = audit()
            a.update(status='model_usage_uncertain', ledger=[{'upstream_http_status': 400, 'outcome': 'failed'}])
            class Executor:
                def run(self, **kwargs):
                    (root / 'model-access.json').write_text(json.dumps(a))
                    raise FormalModelInfrastructureError('accounting not complete')
            result = ScheduledModelExecutor(Executor(), threading.BoundedSemaphore(1)).run(log_path=root / 'agent.log')
            self.assertEqual(result.status, 'agent_error')


if __name__ == '__main__':
    unittest.main()
