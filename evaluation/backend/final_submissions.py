"""Final choice and organizer freeze. No Agent execution happens in this service."""
from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from backend.admin_submissions import AdminSubmissions, ArchiveUnavailable
from backend.evaluation_models import EvaluationConflict, EvaluationUnavailable, stable_digest
from backend.submissions import SubmissionNotFound, SubmissionConflict
from backend.smoke_qualifications import CONFIRMATION_POLICY, CONFIRMED_LOCKED, is_confirmed
from backend.final_dispatch import FinalDispatch, DispatchReviewRequired

DEADLINE = datetime(2026, 11, 13, 16, 0, tzinfo=timezone.utc)


class FinalSubmissionError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class FinalSubmissions:
    def __init__(self, submissions, accounts, evaluations, *, clock=None):
        self.submissions = submissions
        self.accounts = accounts
        self.evaluations = evaluations
        self.store = evaluations.store
        self.competition = accounts.competition_id
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.qualifications = None  # Explicitly enabled with the trusted hosted policy.
        # Kept off until deployment preflight verifies the model gateway and Worker budgets.
        self.dispatch_enabled = os.environ.get("BB_OFFICIAL_BATCH_DISPATCH_ENABLED", "0") == "1"
        self.archives = AdminSubmissions(submissions, accounts, self.store)
        schema = (Path(__file__).parent / "schema/final-submissions-v1.sql").read_text(encoding="utf-8")
        with self.store._connect() as connection:
            connection.executescript(schema)
            connection.execute("INSERT INTO final_submission_locks (competition_id) VALUES (?) "
                               "ON CONFLICT (competition_id) DO NOTHING", (self.competition,))
        self.automatic_dispatch = FinalDispatch(self)

    @contextmanager
    def locked(self):
        # One competition row serializes choices with freeze across web processes.
        with self.store._transaction() as connection:
            suffix = " FOR UPDATE" if self.store.database.is_postgres else ""
            connection.execute("SELECT competition_id FROM final_submission_locks "
                               "WHERE competition_id = ?" + suffix, (self.competition,)).fetchone()
            yield connection

    def _audit(self, connection, actor, role, action, target, details):
        connection.execute("INSERT INTO evaluation_audit_events "
                           "(actor_id, actor_role, action, target_type, target_id, details_json, created_at) "
                           "VALUES (?, ?, ?, 'final_submission', ?, ?, ?)",
                           (actor, role, action, target, json.dumps(details, sort_keys=True), self.clock().isoformat()))

    def _choice(self, connection, team):
        row = connection.execute("SELECT snapshot_json FROM final_submission_choices "
                                 "WHERE competition_id = ? AND team_id = ?", (self.competition, team)).fetchone()
        return json.loads(row["snapshot_json"]) if row else None

    def _batch(self, connection):
        row = connection.execute("SELECT * FROM final_submission_batches WHERE competition_id = ?",
                                 (self.competition,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["roster"] = json.loads(result.pop("roster_json"))
        result["config"] = json.loads(result.pop("config_json") or "null")
        return result

    def _teams(self, *, connection=None):
        borrowed = connection if self.store.database.same_target(self.accounts.database) else None
        with (nullcontext(borrowed) if borrowed is not None else self.accounts.database.connect()) as current:
            return [dict(row) for row in current.execute(
                "SELECT team_id, name, status, captain_user_id FROM teams WHERE competition_id = ? ORDER BY name",
                (self.competition,)).fetchall()]

    def state(self, team):
        with self.store._connect() as connection:
            choice = self._choice(connection, team)
            batch = self._batch(connection)
            member = next((row for row in (batch or {}).get("roster", []) if row["team_id"] == team), None)
            automatic = self.automatic_dispatch.owner_projection(connection, team, choice)
            dispatch_mode = "automatic_only" if (self.evaluations.final_only_dispatch
                or self.automatic_dispatch.owns_dispatch(connection)) else "organizer_controlled"
            legacy_id = (member or {}).get("evaluation_id")
            legacy = connection.execute("SELECT evaluation_id, status FROM full_evaluations "
                "WHERE evaluation_id = ? AND owner_id = ? AND submission_id = ?",
                (legacy_id, team, ((member or {}).get("selection") or {}).get("submission_id"))).fetchone() if legacy_id else None
        current = None
        if choice and self.qualifications is not None:
            try:
                current = self.qualifications.describe(self.submissions.get(choice['submission_id']))
            except SubmissionNotFound:
                current = {'eligible': False, 'status': 'unavailable'}
        locked = self.qualifications is not None and is_confirmed(choice)
        return {"deadline": DEADLINE.isoformat(), "timezone": "Asia/Shanghai",
                "closed": self.clock() >= DEADLINE or batch is not None,
                "selection": choice, "revision": (choice or {}).get("revision", 0),
                "frozen": member is not None, "evaluation_id": legacy["evaluation_id"] if legacy else automatic["evaluation_id"],
                "evaluation_status": legacy["status"] if legacy else automatic["evaluation_status"],
                "evaluation_dispatch_status": automatic["dispatch_status"],
                "evaluation_dispatch_mode": dispatch_mode,
                "frozen_at": batch["frozen_at"] if member else None,
                'confirmation_locked': bool(locked),
                'needs_reconfirmation': bool(choice and self.qualifications is not None and not locked),
                'selection_qualification': current,
                'qualification_contract': self.qualifications.policy.contract_id if self.qualifications else None,
                'qualification_environment': self.qualifications.policy.environment_id if self.qualifications else None}

    def _eligible(self, submission_id, team, *, connection=None):
        try:
            borrowed = connection if self.store.database.same_target(self.submissions.database) else None
            record = (self.submissions.get(submission_id, connection=borrowed) if borrowed is not None
                      else self.submissions.get(submission_id))
            if str(record.get("team_id") or record.get("owner_id")) != team:
                raise SubmissionNotFound("Submission not found.")
            if record.get("status") != "smoke_passed" or (record.get("smoke") or {}).get("status") != "passed":
                raise FinalSubmissionError("This version must pass the Hosted Smoke Test first.")
            if self.qualifications is not None:
                proof_connection = connection if self.store.database.same_target(self.qualifications.store.database) else None
                record = {**record, 'qualification_proof': self.qualifications.proof(record, connection=proof_connection)}
            agent = record.get("agent") or {}
            if not agent.get("name") or not agent.get("version"):
                raise FinalSubmissionError("Qualified Agent metadata is incomplete.")
            stream, _ = self.archives.open_archive(submission_id, record=record)
            stream.close()
            return record
        except SubmissionNotFound:
            raise FinalSubmissionError("Submission not found.", 404) from None
        except ArchiveUnavailable:
            raise FinalSubmissionError("Archive integrity verification failed. Contact the organizers.") from None
        except SubmissionConflict as error:
            raise FinalSubmissionError(str(error)) from None

    def select(self, identity, submission_id, expected_revision, *, acknowledge_lock=False, expected_qualification_id=None):
        if not isinstance(submission_id, str) or type(expected_revision) is not int or expected_revision < 0:
            raise FinalSubmissionError("A submission ID and current revision are required.", 400)
        team = next((row for row in self._teams() if row["team_id"] == identity.team_id), None)
        if identity.is_admin or not team or team["captain_user_id"] != identity.owner_id or team["status"] != "active":
            raise FinalSubmissionError("Only the active team's captain may select a final version.", 403)
        if self.qualifications is not None and acknowledge_lock is not True:
            raise FinalSubmissionError('Confirm that the final version cannot be changed after confirmation.', 400)
        with self.locked() as connection:
            if self.clock() >= DEADLINE or self._batch(connection):
                raise FinalSubmissionError("Final submission selection is closed.")
            previous = self._choice(connection, identity.team_id)
            if expected_revision != (previous or {}).get("revision", 0):
                raise FinalSubmissionError("The final selection changed. Refresh and confirm again.")
            if self.qualifications is not None and is_confirmed(previous) and previous['submission_id'] != submission_id:
                raise FinalSubmissionError(CONFIRMED_LOCKED)
            record = self._eligible(submission_id, identity.team_id, connection=connection)
            if self.qualifications is not None and expected_qualification_id != record['qualification_proof']['qualification_id']:
                raise FinalSubmissionError('The Smoke qualification changed. Refresh and confirm again.')
            if previous and previous["submission_id"] == submission_id and (
                    self.qualifications is None or is_confirmed(previous)):
                choice = previous
            else:
                # Recheck after archive hashing; a request begun before cutoff can finish after it.
                now = self.clock()
                if now >= DEADLINE:
                    raise FinalSubmissionError("Final submission selection is closed.")
                choice = {"submission_id": submission_id, "sha256": record["sha256"],
                          "agent_name": record["agent"]["name"], "agent_version": record["agent"]["version"],
                          "uploaded_at": record["created_at"], "selected_at": now.isoformat(),
                          "selected_by": identity.owner_id, "revision": expected_revision + 1}
                if self.qualifications is not None:
                    choice.update(confirmation_policy=CONFIRMATION_POLICY, qualification_proof=record['qualification_proof'])
                connection.execute("INSERT INTO final_submission_choices "
                                   "(competition_id, team_id, submission_id, revision, snapshot_json) VALUES (?, ?, ?, ?, ?) "
                                   "ON CONFLICT (competition_id, team_id) DO UPDATE SET submission_id = excluded.submission_id, "
                                   "revision = excluded.revision, snapshot_json = excluded.snapshot_json",
                                   (self.competition, identity.team_id, submission_id, choice["revision"], json.dumps(choice)))
                self._audit(connection, identity.owner_id, "participant", "select_final_version", identity.team_id,
                            {"previous": previous, "selection": choice,
                             'explicit_lock_acknowledged': acknowledge_lock if self.qualifications else None})
            self._dispatch_intent(connection, identity.team_id, choice)
        # state() reads through a separate connection and must observe the committed intent.
        return self.state(identity.team_id)

    def _dispatch_intent(self, connection, team, choice):
        try:
            self.automatic_dispatch.record_confirmation(connection, team, choice)
        except DispatchReviewRequired as error:
            raise FinalSubmissionError(str(error)) from None

    def roster(self, *, connection=None):
        with (nullcontext(connection) if connection is not None else self.store._connect()) as current:
            batch = self._batch(current)
            rows = [{"team_id": team["team_id"], "team_name": team["name"], "team_status": team["status"],
                     "selection": self._choice(current, team["team_id"])} for team in self._teams(connection=current)]
        for row in rows:
            row["issue"] = None
            if row["selection"]:
                try:
                    if row["team_status"] != "active":
                        raise FinalSubmissionError("Team is not active.")
                    if self.qualifications is not None and not is_confirmed(row['selection']):
                        raise FinalSubmissionError('The previous final selection requires revalidation and reconfirmation.')
                    record = self._eligible(row["selection"]["submission_id"], row["team_id"], connection=connection)
                    if record["sha256"] != row["selection"]["sha256"]:
                        raise FinalSubmissionError("Selected archive fingerprint changed.")
                    if self.qualifications is not None and record['qualification_proof'] != row['selection'].get('qualification_proof'):
                        raise FinalSubmissionError('The confirmed Smoke qualification no longer matches.')
                except FinalSubmissionError as error:
                    row["issue"] = str(error)
        return {"teams": rows, "batch": batch, "deadline": DEADLINE.isoformat(), "closed": self.clock() >= DEADLINE,
                "roster_digest": stable_digest(rows), "readiness": self.evaluations.readiness(connection=connection)}

    def freeze(self, actor, roster_digest):
        with self.locked() as connection:
            existing = self._batch(connection)
            if existing:
                return existing
            if self.clock() < DEADLINE:
                raise FinalSubmissionError("Freeze is available only after the final submission deadline.")
            preview = self.roster(connection=connection)
            if roster_digest != preview["roster_digest"]:
                raise FinalSubmissionError("The roster changed. Preview it again before freezing.")
            selected = [row for row in preview["teams"] if row["selection"]]
            if not selected or any(row["issue"] for row in selected):
                raise FinalSubmissionError("Resolve selected-version issues before freezing; no versions are silently excluded.")
            batch_id = "FB-" + uuid.uuid4().hex
            connection.execute("INSERT INTO final_submission_batches "
                               "(competition_id, batch_id, frozen_at, frozen_by, roster_json) VALUES (?, ?, ?, ?, ?)",
                               (self.competition, batch_id, self.clock().isoformat(), actor, json.dumps(selected)))
            self._audit(connection, actor, "admin", "freeze_final_roster", batch_id,
                        {"teams": len(selected), "roster_digest": roster_digest})
            return self._batch(connection)

    def configuration(self):
        config = self.evaluations.config
        # Explicit whitelist: never persist credentials or private environment variables.
        return {key: getattr(config, key) for key in (
            "case_ids", "case_set_version", "case_set_digest", "runtime_image_digest", "validator_image_digest",
            "protocol_version", "protocol_config_hash", "feedback_policy", "validator_isolation")}

    def start(self, actor, batch_id, config_digest):
        # All task inserts and the batch marker commit together. Worker cannot see partial dispatch.
        with self.locked() as connection:
            if self.automatic_dispatch.owns_dispatch(connection):
                raise FinalSubmissionError("Confirmed versions use the automatic dispatch queue; legacy batch start is disabled.")
            batch = self._batch(connection)
            if not batch or batch["batch_id"] != batch_id:
                raise FinalSubmissionError("Frozen batch not found.", 404)
            if batch["started_at"]:
                return batch
            if not self.dispatch_enabled:
                raise FinalSubmissionError("Organizer dispatch is disabled pending model, budget and Worker preflight.")
            snapshot = self.configuration()
            if config_digest != stable_digest(snapshot):
                raise FinalSubmissionError("Evaluation configuration changed. Preview it again.")
            if snapshot["feedback_policy"] != "hidden":
                raise FinalSubmissionError("Official batches require the hidden evaluation policy.")
            active_teams = {team["team_id"] for team in self._teams(connection=connection) if team["status"] == "active"}
            for row in batch["roster"]:
                if row["team_id"] not in active_teams:
                    raise FinalSubmissionError("A frozen team is no longer active. Resolve it before dispatch.")
                choice = row["selection"]
                if self.qualifications is not None and not is_confirmed(choice):
                    raise FinalSubmissionError('The previous final selection requires revalidation and reconfirmation.')
                record = self._eligible(choice["submission_id"], row["team_id"], connection=connection)
                if record["sha256"] != choice["sha256"]:
                    raise FinalSubmissionError("Frozen archive fingerprint changed.")
                if self.qualifications is not None and record['qualification_proof'] != choice.get('qualification_proof'):
                    raise FinalSubmissionError('The confirmed Smoke qualification no longer matches.')
                try:
                    result, _ = self.evaluations.create(choice["submission_id"],
                        batch_id + "-" + stable_digest(row["team_id"])[:16], row["team_id"], _connection=connection)
                except (EvaluationConflict, EvaluationUnavailable) as error:
                    raise FinalSubmissionError(str(error)) from None
                row["evaluation_id"] = result["evaluation_id"]
            connection.execute("UPDATE final_submission_batches SET started_at = ?, config_json = ?, roster_json = ? "
                               "WHERE competition_id = ?", (self.clock().isoformat(), json.dumps(snapshot),
                               json.dumps(batch["roster"]), self.competition))
            self._audit(connection, actor, "admin", "start_final_batch", batch_id,
                        {"configuration_digest": config_digest, "teams": len(batch["roster"])})
            return self._batch(connection)
