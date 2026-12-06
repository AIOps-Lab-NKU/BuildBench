"""Trusted versioned Smoke receipts and one-time final-confirmation policy.

The private app explicitly enables this policy. No credentials or Agent-supplied
claims are accepted. Preview/mock receipts cannot qualify production/live runs.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from backend.submissions import SubmissionConflict

CONTRACT_ID = 'hosted-smoke-model-access-v1'
CONFIRMATION_POLICY = 'final-confirm-once-v1'
CURRENT_REQUIRED = 'This version must pass the current Hosted Smoke Test first.'
CONFIRMED_LOCKED = 'The final version is confirmed and cannot be changed.'
RERUN_LOCKED = 'The confirmed final version is locked and cannot be retested.'
MODEL_ACCESS_REQUIRED = ('No successful official model call was verified. Configure the injected model settings '
    'using the model access guide, then rerun the Hosted Smoke Test before confirming a final version.')


class ModelAccessNotVerified(ValueError):
    """A completed repair is not a model-connectivity qualification."""


def successful_model_call(audit, record, runner_id):
    """Trust the organizer ledger, never Agent output or a channel-ready flag."""
    if not isinstance(audit, dict) or audit.get('status') != 'succeeded':
        return False
    if audit.get('mode') == 'live':
        count = audit.get('actual_provider_request_count')
        if type(count) is not int or count < 1:
            return False
    elif audit.get('mode') != 'mock':
        return False
    ledger = audit.get('ledger')
    if not isinstance(ledger, list):
        return False
    team = str(record.get('team_id') or record.get('owner_id'))
    for row in ledger:
        if not isinstance(row, dict):
            continue
        usage = row.get('usage')
        if (row.get('team_id') == team and row.get('run_id') == runner_id and row.get('case_id') == 'hello'
                and row.get('route') == '/v1/chat/completions' and row.get('outcome') == 'completed'
                and row.get('upstream_http_status') == 200 and row.get('usage_complete') is True
                and row.get('frozen') is False and isinstance(usage, dict)
                and all(type(usage.get(key)) is int and usage[key] >= 0 for key in ('input_tokens', 'output_tokens'))):
            return True
    return False


@dataclass(frozen=True)
class QualificationPolicy:
    environment_id: str
    model_mode: str
    contract_id: str = CONTRACT_ID

    def __post_init__(self):
        if (self.environment_id, self.model_mode) not in (
                ('private-preproduction', 'mock'), ('production', 'live')):
            raise ValueError('Explicit matching qualification environment/model mode required')
        if not self.contract_id or len(self.contract_id) > 100:
            raise ValueError('A stable organizer qualification contract is required')


def is_confirmed(choice):
    return bool(choice and choice.get('confirmation_policy') == CONFIRMATION_POLICY
        and choice.get('qualification_proof'))


class SmokeQualifications:
    def __init__(self, store, competition, submissions, policy, *, clock=None):
        self.store, self.competition, self.submissions, self.policy = store, competition, submissions, policy
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        with store._connect() as connection:
            connection.executescript((Path(__file__).parent/'schema/smoke-qualifications-v1.sql').read_text())

    @contextmanager
    def locked(self):
        # Same competition lock as final selection, freeze and official dispatch.
        with self.store._transaction() as connection:
            suffix = ' FOR UPDATE' if self.store.database.is_postgres else ''
            connection.execute('SELECT competition_id FROM final_submission_locks WHERE competition_id = ?'+suffix,
                (self.competition,)).fetchone()
            yield connection

    def _choice(self, connection, team):
        row = connection.execute('SELECT snapshot_json FROM final_submission_choices '
            'WHERE competition_id = ? AND team_id = ?', (self.competition, team)).fetchone()
        return json.loads(row['snapshot_json']) if row else None

    def _rows(self, connection, submission_id):
        return [dict(row) for row in connection.execute('SELECT * FROM smoke_qualification_runs '
            'WHERE competition_id = ? AND submission_id = ? ORDER BY attempt_no DESC',
            (self.competition, submission_id)).fetchall()]

    def _matching(self, row, record):
        return (row['contract_id'] == self.policy.contract_id
            and row['environment_id'] == self.policy.environment_id and row['model_mode'] == self.policy.model_mode
            and row['archive_sha256'] == record['sha256'])

    def _verified_model_receipt(self, row, record):
        """Revalidate old current receipts without erasing history or trusting a new flag."""
        try:
            receipt = json.loads(row['receipt_json'])
            runner_id = 'hosted-'+record['id']+'-'+row['run_id'][-12:]
            if (receipt.get('qualification_id') != row['run_id'] or receipt.get('submission_id') != record['id']
                    or receipt.get('archive_sha256') != record['sha256']
                    or receipt.get('contract_id') != self.policy.contract_id
                    or receipt.get('environment') != self.policy.environment_id
                    or receipt.get('model_mode') != self.policy.model_mode
                    or receipt.get('runner_run_id') != runner_id):
                return False
            path = self.submissions.submission_dir(record['id'])/'smoke/cases/hello/model-access.json'
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents) or not path.is_file():
                return False
            if path.stat().st_size > 2*1024*1024:
                return False
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != receipt.get('evidence_sha256', {}).get('model-access.json'):
                return False
            audit = json.loads(raw)
            return audit.get('mode') == self.policy.model_mode and successful_model_call(audit, record, runner_id)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            return False

    def describe(self, record, *, connection=None):
        if connection is None:
            with self.store._connect() as current:
                return self.describe(record, connection=current)
        rows = self._rows(connection, record['id'])
        current = next((row for row in rows if self._matching(row, record)), None)
        smoke = record.get('smoke') or {}
        historical_pass = any(row['status'] == 'passed' for row in rows) or smoke.get('status') == 'passed'
        ready = bool(current and current['status'] == 'passed' and current['receipt_json']
            and smoke.get('qualification_run_id') == current['run_id']
            and record.get('status') == 'smoke_passed' and smoke.get('status') == 'passed')
        reason = smoke.get('qualification_failure') if current else None
        if ready and not self._verified_model_receipt(current, record):
            ready, reason = False, 'model_access_required'
        team = str(record.get('team_id') or record.get('owner_id'))
        choice = self._choice(connection, team)
        selected_locked = is_confirmed(choice) and choice['submission_id'] == record['id']
        state = current['status'] if current else 'legacy_passed' if historical_pass else 'not_run'
        if current and current['status'] == 'passed' and not ready:
            state = 'needs_revalidation'
        return {'contract_id': self.policy.contract_id, 'environment': self.policy.environment_id,
            'model_mode': self.policy.model_mode, 'status': state, 'eligible': ready,
            'reason': reason if reason == 'model_access_required' else None,
            'run_id': current['run_id'] if ready else None,
            'historical_pass_retained': bool(historical_pass and (not ready or len(rows) > 1)),
            'history_count': len(rows) or (1 if smoke.get('status') in ('passed', 'failed', 'infrastructure_error') else 0),
            'can_rerun': not selected_locked and record.get('status') in
                ('qualified', 'smoke_passed', 'smoke_failed', 'infrastructure_error')}

    def proof(self, record, *, connection=None):
        if connection is None:
            with self.store._connect() as current:
                return self.proof(record, connection=current)
        state = self.describe(record, connection=connection)
        if not state['eligible']:
            raise SubmissionConflict(MODEL_ACCESS_REQUIRED if state.get('reason') == 'model_access_required' else CURRENT_REQUIRED)
        row = next(row for row in self._rows(connection, record['id']) if row['run_id'] == state['run_id'])
        return json.loads(row['receipt_json'])

    @contextmanager
    def begin(self, submission_id):
        with self.locked() as connection:
            record = self.submissions.get(submission_id)
            team = str(record.get('team_id') or record.get('owner_id'))
            choice = self._choice(connection, team)
            if is_confirmed(choice) and choice['submission_id'] == submission_id:
                raise SubmissionConflict(RERUN_LOCKED)
            if record.get('status') not in ('qualified', 'smoke_passed', 'smoke_failed', 'infrastructure_error'):
                raise SubmissionConflict('A Smoke Test is already running or this submission is not ready.')
            active = connection.execute('SELECT run_id FROM smoke_qualification_runs WHERE competition_id = ? '
                "AND team_id = ? AND status IN ('queued', 'running')", (self.competition, team)).fetchone()
            if active:
                raise SubmissionConflict('Only one Hosted Smoke Test per team may run at a time.')
            archive = self.submissions.submission_dir(submission_id)/'agent-submission.zip'
            if archive.is_symlink() or hashlib.sha256(archive.read_bytes()).hexdigest() != record['sha256']:
                raise SubmissionConflict('Archive integrity verification failed. Contact the organizers.')
            previous = dict(record.get('smoke') or {})
            rows = self._rows(connection, submission_id)
            if previous.get('status') in ('passed', 'failed', 'infrastructure_error') and not rows:
                connection.execute('INSERT INTO smoke_qualification_runs (run_id, competition_id, team_id, '
                    'submission_id, archive_sha256, attempt_no, contract_id, environment_id, model_mode, status, '
                    'queued_at, finished_at, legacy_snapshot_json) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)',
                    ('LEGACY-'+submission_id, self.competition, team, submission_id, record['sha256'],
                     'legacy-unversioned', 'legacy', 'unknown', previous['status'],
                     previous.get('queued_at') or record['created_at'], previous.get('finished_at'), json.dumps(previous)))
            attempt_no = max([row['attempt_no'] for row in rows] or [0])+1
            context = {'qualification_run_id': 'SQ-'+uuid.uuid4().hex,
                'contract_id': self.policy.contract_id, 'environment': self.policy.environment_id,
                'model_mode': self.policy.model_mode, 'queued_at': self.clock().isoformat()}
            connection.execute('INSERT INTO smoke_qualification_runs (run_id, competition_id, team_id, '
                'submission_id, archive_sha256, attempt_no, contract_id, environment_id, model_mode, status, queued_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (context['qualification_run_id'], self.competition, team, submission_id, record['sha256'],
                 attempt_no, self.policy.contract_id, self.policy.environment_id, self.policy.model_mode, 'queued', context['queued_at']))
            yield record, context

    def mark_running(self, record):
        with self.locked() as connection:
            row = connection.execute("UPDATE smoke_qualification_runs SET status = 'running' WHERE run_id = ? "
                "AND competition_id = ? AND status = 'queued'", (record['smoke']['qualification_run_id'], self.competition))
            if row.rowcount != 1:
                raise SubmissionConflict('Smoke qualification attempt is no longer active.')

    def validate_success(self, record, smoke_dir, outcome):
        # Read organizer-produced evidence, never the Agent's self-reported success.
        case = Path(smoke_dir)/'cases/hello'
        evidence = {}
        for name in ('model-access.json', 'initial-build-result.json', 'build-result.json'):
            path = case/name
            if path.is_symlink() or path.stat().st_size > 2*1024*1024:
                raise ValueError('Invalid trusted Smoke evidence')
            evidence[name] = json.loads(path.read_text())
        model, initial, final = (evidence[name] for name in ('model-access.json','initial-build-result.json','build-result.json'))
        if (outcome.status != 'succeeded' or model.get('status') != 'succeeded'
                or model.get('mode') != self.policy.model_mode or not model.get('ready_before_agent_entrypoint')
                or not all(model.get(key) is True for key in ('task_credential_revoked', 'model_runtime_removed', 'disposable_container_removed'))
                or initial.get('status') != 'failed' or final.get('status') != 'succeeded'
                or final.get('artifact_validation_passed') is not True):
            raise ValueError('Smoke completion lacks the current model/independent-build evidence')
        runner_id = Path(outcome.run_dir or '').name
        expected = 'hosted-'+record['id']+'-'+record['smoke']['qualification_run_id'][-12:]
        if runner_id != expected:
            raise ValueError('Smoke evidence belongs to a different attempt')
        if not successful_model_call(model, record, runner_id):
            raise ModelAccessNotVerified(MODEL_ACCESS_REQUIRED)
        archive = self.submissions.submission_dir(record['id'])/'agent-submission.zip'
        if archive.is_symlink() or hashlib.sha256(archive.read_bytes()).hexdigest() != record['sha256']:
            raise ValueError('Smoke archive fingerprint changed')
        return {name: hashlib.sha256((case/name).read_bytes()).hexdigest() for name in evidence}

    @contextmanager
    def complete(self, record, status, *, outcome=None, evidence_hashes=None):
        with self.locked() as connection:
            run_id = record['smoke']['qualification_run_id']
            row = connection.execute('SELECT * FROM smoke_qualification_runs WHERE run_id = ? AND competition_id = ?',
                (run_id, self.competition)).fetchone()
            if (not row or row['status'] not in ('queued', 'running') or not self._matching(row, record)
                    or row['submission_id'] != record['id']):
                raise SubmissionConflict('Smoke qualification attempt is no longer active.')
            if status not in ('passed', 'failed', 'infrastructure_error'):
                raise ValueError('Invalid terminal qualification status')
            finished = self.clock().isoformat()
            receipt = None
            if status == 'passed':
                if not evidence_hashes or outcome is None:
                    raise ValueError('Trusted evidence is required to issue a qualification')
                receipt = {'qualification_id': run_id, 'submission_id': record['id'],
                    'archive_sha256': record['sha256'], 'contract_id': self.policy.contract_id,
                    'environment': self.policy.environment_id, 'model_mode': self.policy.model_mode,
                    'runner_run_id': Path(outcome.run_dir).name, 'finished_at': finished,
                    'evidence_sha256': evidence_hashes}
            connection.execute('UPDATE smoke_qualification_runs SET status = ?, finished_at = ?, receipt_json = ? '
                'WHERE run_id = ?', (status, finished, json.dumps(receipt) if receipt else None, run_id))
            yield finished

    def recover_interrupted(self):
        # Startup only, after the private preflight proves no live queue is active.
        with self.locked() as connection:
            connection.execute("UPDATE smoke_qualification_runs SET status = 'infrastructure_error', finished_at = ? "
                "WHERE competition_id = ? AND status IN ('queued', 'running')", (self.clock().isoformat(), self.competition))
