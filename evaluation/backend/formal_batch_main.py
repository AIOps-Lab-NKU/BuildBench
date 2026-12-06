"""Freeze and dispatch the confirmed official roster without restarting the website."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from backend.account_store import AccountStore
from backend.evaluation_models import stable_digest
from backend.evaluation_service import EvaluationService
from backend.evaluation_store import EvaluationStore
from backend.final_dispatch import EXECUTOR_POLICY, DispatchReviewRequired
from backend.final_submissions import DEADLINE, FinalSubmissions
from backend.formal_worker_main import bounded_json, load_runtime
from backend.runtime_baseline import sha256_file
from backend.smoke_qualifications import QualificationPolicy, SmokeQualifications, is_confirmed
from backend.submissions import SubmissionService, SubmissionStore


def require_closed(now):
    if now < DEADLINE:
        raise ValueError('The final submission deadline has not passed')


def register_confirmed(finals, connection, roster, *, enqueue):
    dispatcher = finals.automatic_dispatch
    ready, review = [], {}
    for row in roster:
        team = row['team_id']
        if row['issue'] or not dispatcher._current_confirmation(row['selection']):
            review[team] = 'confirmation_evidence_unavailable'
            continue
        if enqueue:
            try:
                dispatcher.record_confirmation(connection, team, row['selection'])
            except DispatchReviewRequired as error:
                if str(error) != 'confirmed_selection_changed':
                    raise
                review[team] = str(error)
                continue
        ready.append(row)
    return ready, review


def confirmed_rows(finals, connection, *, include):
    rows = []
    for team in finals._teams(connection=connection):
        team_id = team['team_id']
        if include(team_id):
            selection = finals._choice(connection, team_id)
            if is_confirmed(selection):
                rows.append({'team_id': team_id, 'team_name': team['name'], 'team_status': team['status'],
                             'selection': selection, 'issue': None if team['status'] == 'active' else 'Team is not active.'})
    return rows


def freeze_confirmed(finals):
    require_closed(finals.clock())
    dispatcher = finals.automatic_dispatch
    with finals.locked() as connection:
        snapshot, digest = dispatcher._plan(connection)
        batch = finals._batch(connection)
        if batch:
            if batch['config'] != snapshot:
                raise ValueError('Existing official configuration differs')
            batch_id = batch['batch_id']
            frozen = {row['team_id'] for row in batch['roster']}
            added = confirmed_rows(finals, connection, include=lambda team: team not in frozen)
            roster = batch['roster'] + added
            if added:
                connection.execute('UPDATE final_submission_batches SET roster_json = ? WHERE competition_id = ?',
                                   (json.dumps(roster), finals.competition))
                finals._audit(connection, 'formal-organizer', 'admin', 'extend_confirmed_formal_roster', batch_id,
                              {'submissions': {row['team_id']: row['selection']['submission_id'] for row in added}})
        else:
            roster = [row for row in finals.roster(connection=connection)['teams'] if is_confirmed(row['selection'])]
            if not roster:
                raise ValueError('No confirmed final submissions')
            selected = {row['team_id']: row['selection'] for row in roster}
            batch_id = 'FB-' + uuid.uuid4().hex
            connection.execute(
                'INSERT INTO final_submission_batches '
                '(competition_id, batch_id, frozen_at, frozen_by, roster_json, config_json) VALUES (?, ?, ?, ?, ?, ?)',
                (finals.competition, batch_id, finals.clock().isoformat(), 'formal-organizer',
                 json.dumps(roster), json.dumps(snapshot)))
            finals._audit(connection, 'formal-organizer', 'admin', 'freeze_confirmed_formal_roster', batch_id,
                          {'teams': len(roster), 'configuration_digest': digest,
                           'roster_digest': stable_digest(selected)})
        register_confirmed(finals, connection, added if batch else roster, enqueue=True)
        return batch_id, [row['team_id'] for row in roster]


def dispatch_confirmed(finals, batch_id, teams):
    dispatcher = finals.automatic_dispatch
    with finals.locked() as connection:
        batch = finals._batch(connection)
        if not batch or batch['batch_id'] != batch_id:
            raise ValueError('Frozen final batch changed before dispatch')
        pending = {row['team_id']: row['selection'] for row in batch['roster']
                   if row['team_id'] in teams and 'evaluation_id' not in row}
        current = confirmed_rows(finals, connection, include=pending.__contains__) if pending else []
        roster = [row for row in current if row['team_id'] in pending and row['selection'] == pending[row['team_id']]]
        ready, review = register_confirmed(finals, connection, roster, enqueue=True)
        review.update(dict.fromkeys(pending.keys() - {row['team_id'] for row in roster}, 'confirmed_selection_changed'))
    outcomes = {row['team_id']: dispatcher.dispatch_one(row['team_id']) for row in ready}
    shared_errors = set(outcomes.values()) - {'dispatched', 'blocked', 'waiting_for_readiness', 'absent'}
    if shared_errors:
        raise ValueError('Formal dispatch unavailable: ' + ', '.join(sorted(shared_errors)))
    with finals.locked() as connection:
        batch = finals._batch(connection)
        if not batch or batch['batch_id'] != batch_id:
            raise ValueError('Frozen final batch changed before recording dispatch')
        dispatched = 0
        roster = []
        for frozen in batch['roster']:
            team = frozen['team_id']
            row = dict(frozen)
            if 'evaluation_id' in row:
                dispatched += 1
            elif outcomes.get(team) == 'dispatched':
                intent = connection.execute(
                    "SELECT evaluation_id FROM final_dispatch_outbox WHERE competition_id = ? AND team_id = ? "
                    "AND state = 'dispatched'", (finals.competition, team)).fetchone()
                row['evaluation_id'] = intent['evaluation_id']
                row.pop('dispatch_review', None)
                dispatched += 1
            elif team in pending:
                row['dispatch_review'] = review.get(team, outcomes.get(team, 'blocked'))
            roster.append(row)
        if roster != batch['roster'] or not batch['started_at']:
            connection.execute('UPDATE final_submission_batches SET started_at = ?, roster_json = ? '
                               'WHERE competition_id = ?',
                               (batch['started_at'] or finals.clock().isoformat(), json.dumps(roster), finals.competition))
            finals._audit(connection, 'formal-organizer', 'admin', 'start_confirmed_formal_batch',
                          batch_id, {'teams': dispatched, 'review': {row['team_id']: row['dispatch_review']
                                     for row in roster if 'dispatch_review' in row}})
    return dispatched


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('freeze', 'dispatch'))
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    args = parser.parse_args()
    require_closed(datetime.now(timezone.utc))
    if sha256_file(args.manifest) != args.manifest_sha256:
        raise ValueError('Accepted formal runtime manifest changed')
    manifest = bounded_json(args.manifest)
    if manifest.get('scope') != 'official-hidden-150' or manifest.get('not_before_utc') != DEADLINE.isoformat():
        raise ValueError('Only the accepted 150-Case post-deadline runtime is supported')
    database = os.environ.get('BB_DATABASE_URL', '')
    if not database.startswith(('postgresql://', 'postgres://')):
        raise ValueError('The existing production PostgreSQL database is required')
    configuration, executor, _, _ = load_runtime(manifest, database=database)
    if args.action == 'freeze':
        current = executor._fresh_host()
        executor._prepare_identity.current = current
        try:
            for case in executor.cases.values():
                executor.check_case(case, current=current)
            executor.live_identity.verify_unchanged(current.facts)
        finally:
            del executor._prepare_identity.current
    configuration = replace(configuration, require_live_worker=True)
    data = Path(manifest['submission_root']).parent
    submissions = SubmissionStore(data, database_target=database)
    accounts = AccountStore(database, competition_id=manifest['competition_id'])
    store = EvaluationStore(database)
    evaluation = EvaluationService(store, SubmissionService(submissions, Path(manifest['kit_root'])), configuration)
    finals = FinalSubmissions(submissions, accounts, evaluation)
    finals.qualifications = SmokeQualifications(store, finals.competition, submissions,
                                               QualificationPolicy('production', 'live'))
    dispatcher = finals.automatic_dispatch
    dispatcher.enabled = True
    dispatcher.executor_policy = EXECUTOR_POLICY
    dispatcher.approved_configuration_digest = stable_digest(finals.configuration())
    batch_id, teams = freeze_confirmed(finals)
    if args.action == 'dispatch':
        if not evaluation.readiness()['ready']:
            raise ValueError('No accepted live formal worker is ready')
        count = dispatch_confirmed(finals, batch_id, teams)
        print(json.dumps({'batch': batch_id, 'status': 'dispatched', 'teams': count}))
    else:
        print(json.dumps({'batch': batch_id, 'status': 'frozen', 'teams': len(teams)}))


if __name__ == '__main__':
    main()
