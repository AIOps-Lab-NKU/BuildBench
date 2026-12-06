"""Actual host callback/error paths with inert external boundaries."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend import formal_model_process as host


class BeginAuditTests(unittest.TestCase):
    def exercise(self, mode):
        image = 'sha256:' + 'a' * 64
        written, sessions = [], []
        state = {'exists': False, 'name': None, 'labels': {}}
        ticks = iter(range(0, 20000, 1201))

        class Session:
            def __init__(self, policy, team, run, case):
                self.labels = {'team_id': team, 'run_id': run, 'case_id': case}
                self.records, self.requests, self.token, self.revoked = [], 0, 'fixture-token', False
                sessions.append(self)

            def revoke(self):
                self.revoked = True

        @contextmanager
        def gateway(*args):
            yield

        def docker(args, timeout=30):
            if args[0] == 'image':
                return image
            if args[0] == 'create':
                if mode == 'create-error':
                    raise RuntimeError('inert startup failure')
                state['exists'] = True
                state['name'] = args[args.index('--name') + 1]
                state['labels'] = dict(args[i+1].split('=', 1) for i, value in enumerate(args) if value == '--label')
                return 'b' * 64
            if args[0] == 'inspect':
                if '--format' in args:
                    return '0'
                return json.dumps([{'Id': 'b' * 64, 'Image': image, 'Name': '/' + state['name'],
                                    'Config': {'Labels': state['labels']}}])
            if args[0] == 'ps':
                return 'b' * 64 if state['exists'] else ''
            if args[0] == 'rm':
                state['exists'] = False
                return ''
            raise AssertionError('Unexpected inert Docker call: ' + args[0])

        class Process:
            stdout = None

            def poll(self):
                return 0 if mode == 'normal' or not state['exists'] else None

            def wait(self, timeout):
                return 0

        def popen(*args, **kwargs):
            if mode != 'setup-timeout':
                sessions[-1].begin_agent()
            return Process()

        modules = {
            'bb_gateway.core': SimpleNamespace(Gateway=lambda *args, **kwargs: None,
                NativeTransport=lambda *args: None, Policy=lambda **kwargs: SimpleNamespace(**kwargs), Session=Session),
            'bb_gateway.credentials': SimpleNamespace(load_key=lambda *args: 'inert-never-a-real-key'),
            'bb_gateway.participant': SimpleNamespace(ChatTransport=lambda *args: None),
            'bb_gateway.server': SimpleNamespace(UnixGateway=gateway),
            'hosted_smoke_mvp.executor': SimpleNamespace(docker=docker,
                launch_args=lambda *args: ['sha256:8fb099199b9f2d70342674bd9dbccd3ed03a258f26bbd1d556822c6dfc60c317'],
                inspect_configuration=lambda *args: {}, drain_agent_log=lambda *args: None,
                write_json=lambda path, value: written.append(deepcopy(value))),
        }
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict('sys.modules', modules), \
                patch.object(host.os, 'getuid', return_value=1000, create=True), \
                patch.object(host.os, 'geteuid', return_value=1000, create=True), \
                patch.object(host.time, 'monotonic', side_effect=lambda: next(ticks)), \
                patch.object(host.subprocess, 'Popen', side_effect=popen), \
                patch('backend.formal_model.FormalModelSettings.validate'), \
                patch('backend.formal_dependency_view.bind_args', return_value=[]), \
                patch('backend.formal_dependency_view.inspect_model', return_value={}):
            root = Path(temporary)
            payload = {'team_id': 'organizer-fixture', 'run_id': 'fixture-run', 'case_id': 'fixture-case',
                'runtime_root': str(root), 'key_file': str(root / 'not-a-key'), 'image': image,
                'entrypoint': ['python3', '/agent/inert.py'], 'timeout_seconds': 1200,
                'workspace_bytes': 1024**3, 'request_timeout_seconds': 600, 'max_output_tokens': 32768,
                'agent_dir': str(root), 'workspace': str(root), 'audit_path': str(root / 'audit.json'),
                'upstream_model': 'gpt-6.1-sol'}
            code = host.run(payload)
        return code, written, state

    def test_real_begin_callback_is_persisted_before_normal_exit(self):
        code, rows, _ = self.exercise('normal')
        self.assertEqual(code, 0)
        self.assertEqual(rows[-1]['upstream_model'], 'gpt-6.1-sol')
        self.assertFalse(rows[0]['ready_before_agent_entrypoint'])
        self.assertTrue(rows[1]['ready_before_agent_entrypoint'])
        self.assertEqual(rows[1]['status'], 'agent_running')
        self.assertTrue(rows[-1]['ready_before_agent_entrypoint'])

    def test_agent_timeout_keeps_host_readiness_and_cleanup_evidence(self):
        code, rows, state = self.exercise('agent-timeout')
        self.assertEqual(code, 1)
        audit = rows[-1]
        self.assertEqual(audit['timeout_phase'], 'agent_execution')
        self.assertTrue(audit['ready_before_agent_entrypoint'])
        self.assertEqual(audit['actual_provider_request_count'], 0)
        for name in ('task_credential_revoked', 'disposable_container_removed', 'model_runtime_removed'):
            self.assertTrue(audit[name])
        self.assertFalse(state['exists'])

    def test_setup_timeout_never_claims_an_agent_started(self):
        _, rows, _ = self.exercise('setup-timeout')
        self.assertEqual(rows[-1]['timeout_phase'], 'model_access_setup')
        self.assertTrue(all(r['ready_before_agent_entrypoint'] is False for r in rows))

    def test_startup_failure_never_claims_readiness(self):
        _, rows, _ = self.exercise('create-error')
        self.assertFalse(rows[-1]['ready_before_agent_entrypoint'])


if __name__ == '__main__':
    unittest.main()
