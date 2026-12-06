"""Durable confirmation-to-queue handoff, never an Agent/build executor.

The outbox, immutable plan, Evaluation and CaseRuns share one database commit.
Only pending, never-dispatched intents are reconciled. Paid execution belongs to
the separately reviewed executor; its no-retry contract is an activation gate.
"""
from __future__ import annotations

import json
import os
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.evaluation_models import EvaluationConflict, EvaluationUnavailable, stable_digest
from backend.smoke_qualifications import is_confirmed


EXECUTOR_POLICY = "confirmed-final-no-retry-v1"
_QUEUE_CREATION = ContextVar("confirmed_final_queue_creation", default=None)


class DispatchReviewRequired(EvaluationConflict):
    """Fail closed using a stable code, not a possibly sensitive exception."""


class FinalDispatch:
    def __init__(self, finals, *, enabled=None, approved_configuration_digest=None, executor_policy=None):
        self.finals = finals
        self.store = finals.store
        self.competition = finals.competition
        self.enabled = (os.environ.get("BB_FINAL_AUTO_DISPATCH_ENABLED", "0") == "1"
                        if enabled is None else enabled)
        self.approved_configuration_digest = (os.environ.get("BB_FINAL_AUTO_DISPATCH_CONFIG_DIGEST", "")
            if approved_configuration_digest is None else approved_configuration_digest)
        self.executor_policy = (os.environ.get("BB_FINAL_AUTO_DISPATCH_EXECUTOR_POLICY", "")
            if executor_policy is None else executor_policy)
        with self.store._connect() as connection:
            connection.executescript((Path(__file__).parent / "schema/final-dispatch-v1.sql").read_text(encoding="utf-8"))
        finals.evaluations.final_dispatch_guard = self

    def final_only_creation_required(self, *, connection=None):
        # A feature pause/restart must not reopen the manual route for a competition
        # whose confirmations have already entered the immutable dispatch workflow.
        if self.enabled:
            return True
        if connection is not None:
            return self.owns_dispatch(connection)
        with self.store._connect() as connection:
            return self.owns_dispatch(connection)

    @contextmanager
    def _creation_scope(self, connection, row):
        token = _QUEUE_CREATION.set((connection, self.competition, row["team_id"],
            row["submission_id"], row["idempotency_key"]))
        try:
            yield
        finally:
            _QUEUE_CREATION.reset(token)

    def authorize_creation(self, connection, submission_id, owner_id, idempotency_key):
        """Service-layer gate; an HTTP ID/key/flag cannot supply this scope."""
        denied = "Official evaluation accepts only the confirmed final version through automatic dispatch."
        scope = _QUEUE_CREATION.get()
        if (not self.enabled or connection is None or scope is None or scope[0] is not connection
                or scope[1:] != (self.competition, owner_id, submission_id, idempotency_key)):
            raise EvaluationConflict(denied)
        row = connection.execute("SELECT * FROM final_dispatch_outbox WHERE competition_id = ? AND team_id = ?",
            (self.competition, owner_id)).fetchone()
        if (not row or row["state"] != "pending" or row["submission_id"] != submission_id
                or row["idempotency_key"] != idempotency_key):
            raise EvaluationConflict(denied)
        snapshot, digest = self._plan(connection)
        if row["configuration_digest"] != digest or json.loads(row["configuration_json"]) != snapshot:
            raise EvaluationConflict(denied)
        self._verify_confirmation(connection, row)

    def _current_policy(self):
        qualifications = self.finals.qualifications
        return bool(qualifications and qualifications.policy.environment_id == "production"
                    and qualifications.policy.model_mode == "live")

    def _current_confirmation(self, choice):
        if not self._current_policy() or not is_confirmed(choice):
            return False
        proof = choice.get("qualification_proof") or {}
        policy = self.finals.qualifications.policy
        return (isinstance(proof, dict) and proof.get("contract_id") == policy.contract_id
                and proof.get("environment") == policy.environment_id and proof.get("model_mode") == policy.model_mode
                and proof.get("submission_id") == choice.get("submission_id")
                and proof.get("archive_sha256") == choice.get("sha256")
                and bool(proof.get("qualification_id")))

    def record_confirmation(self, connection, team, choice):
        """Called inside FinalSubmissions.locked(), never after that commit."""
        if not self.enabled or not self._current_confirmation(choice):
            return False
        digest = stable_digest(choice)
        existing = connection.execute("SELECT confirmation_digest FROM final_dispatch_outbox "
            "WHERE competition_id = ? AND team_id = ?", (self.competition, team)).fetchone()
        if existing:
            if existing["confirmation_digest"] != digest:
                raise DispatchReviewRequired("confirmed_selection_changed")
            return False
        now = self.finals.clock().isoformat()
        snapshot = json.loads(json.dumps(self.finals.configuration()))
        configuration_digest = stable_digest(snapshot)
        key = "final-" + stable_digest({"competition_id": self.competition, "team_id": team,
            "submission_id": choice["submission_id"], "sha256": choice["sha256"]})
        connection.execute("INSERT INTO final_dispatch_outbox (competition_id, team_id, submission_id, "
            "submission_sha256, confirmation_revision, confirmation_digest, confirmation_json, idempotency_key, "
            "configuration_digest, configuration_json, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (self.competition, team, choice["submission_id"], choice["sha256"], choice["revision"], digest,
             json.dumps(choice, sort_keys=True), key, configuration_digest, json.dumps(snapshot, sort_keys=True), now, now))
        self.finals._audit(connection, "final-dispatch", "system", "final_dispatch_intent", team,
            {"submission_id": choice["submission_id"], "confirmation_digest": digest,
             "configuration_digest": configuration_digest})
        return True

    def reconcile_confirmations(self):
        """Backfill current confirmations only; never choose or confirm for a team."""
        if not self.enabled or not self._current_policy():
            return 0
        added = 0
        with self.finals.locked() as connection:
            rows = connection.execute("SELECT team_id, snapshot_json FROM final_submission_choices "
                "WHERE competition_id = ? ORDER BY team_id", (self.competition,)).fetchall()
            for row in rows:
                choice = json.loads(row["snapshot_json"])
                added += int(self.record_confirmation(connection, row["team_id"], choice))
        return added

    def owns_dispatch(self, connection):
        """Prevent a later legacy freeze/start from becoming a second dispatch route."""
        return self.enabled or connection.execute("SELECT 1 FROM final_dispatch_outbox WHERE competition_id = ? "
            "LIMIT 1", (self.competition,)).fetchone() is not None

    def owner_projection(self, connection, team, choice):
        """Read only this team's exact final-choice lifecycle; no results/diagnostics."""
        result = {"evaluation_id": None, "evaluation_status": None, "dispatch_status": None}
        if not is_confirmed(choice):
            return result
        row = connection.execute("SELECT state, submission_id, submission_sha256, confirmation_digest, evaluation_id "
            "FROM final_dispatch_outbox WHERE competition_id = ? AND team_id = ?", (self.competition, team)).fetchone()
        if not row:
            if self.enabled and self._current_confirmation(choice):
                result.update(evaluation_status="pending_dispatch", dispatch_status="pending")
            return result
        if (row["confirmation_digest"] != stable_digest(choice) or row["submission_id"] != choice["submission_id"]
                or row["submission_sha256"] != choice["sha256"]):
            result.update(evaluation_status="organizer_review", dispatch_status="blocked")
            return result
        result["dispatch_status"] = row["state"]
        if row["state"] != "dispatched":
            result["evaluation_status"] = "pending_dispatch" if row["state"] == "pending" else "organizer_review"
            return result
        evaluation = connection.execute("SELECT evaluation_id, status FROM full_evaluations WHERE evaluation_id = ? "
            "AND owner_id = ? AND submission_id = ? AND submission_sha256 = ?",
            (row["evaluation_id"], team, choice["submission_id"], choice["sha256"])).fetchone()
        if evaluation:
            result.update(evaluation_id=evaluation["evaluation_id"], evaluation_status=evaluation["status"])
        else:
            result.update(evaluation_status="organizer_review", dispatch_status="blocked")
        return result

    def _plan(self, connection):
        if not self.enabled:
            raise DispatchReviewRequired("automatic_dispatch_disabled")
        if not self._current_policy():
            raise DispatchReviewRequired("current_live_qualification_required")
        if self.executor_policy != EXECUTOR_POLICY:
            raise DispatchReviewRequired("executor_no_retry_preflight_required")
        if not re.fullmatch(r"[0-9a-f]{64}", self.approved_configuration_digest):
            raise DispatchReviewRequired("configuration_approval_required")
        snapshot = json.loads(json.dumps(self.finals.configuration()))
        digest = stable_digest(snapshot)
        if snapshot["feedback_policy"] != "hidden":
            raise DispatchReviewRequired("hidden_feedback_required")
        if digest != self.approved_configuration_digest:
            raise DispatchReviewRequired("configuration_changed")
        row = connection.execute("SELECT * FROM final_dispatch_plans WHERE competition_id = ?",
            (self.competition,)).fetchone()
        if row:
            if (row["configuration_digest"] != digest or json.loads(row["configuration_json"]) != snapshot
                    or row["executor_policy"] != self.executor_policy):
                raise DispatchReviewRequired("pinned_configuration_changed")
        else:
            connection.execute("INSERT INTO final_dispatch_plans (competition_id, configuration_digest, "
                "configuration_json, executor_policy, created_at) VALUES (?, ?, ?, ?, ?)",
                (self.competition, digest, json.dumps(snapshot, sort_keys=True), self.executor_policy,
                 self.finals.clock().isoformat()))
            self.finals._audit(connection, "final-dispatch", "system", "pin_final_dispatch_plan", self.competition,
                {"configuration_digest": digest, "executor_policy": self.executor_policy})
        return snapshot, digest

    def _verify_confirmation(self, connection, row):
        # Import here to keep FinalSubmissions' small integration free of cycles.
        from backend.final_submissions import FinalSubmissionError
        choice = self.finals._choice(connection, row["team_id"])
        if not self._current_confirmation(choice) or stable_digest(choice) != row["confirmation_digest"]:
            raise DispatchReviewRequired("confirmed_selection_changed")
        team = next((team for team in self.finals._teams(connection=connection) if team["team_id"] == row["team_id"]), None)
        if not team or team["status"] != "active":
            raise DispatchReviewRequired("team_not_active")
        try:
            record = self.finals._eligible(row["submission_id"], row["team_id"], connection=connection)
        except FinalSubmissionError:
            raise DispatchReviewRequired("confirmation_evidence_unavailable") from None
        if record["sha256"] != row["submission_sha256"] or record["qualification_proof"] != choice["qualification_proof"]:
            raise DispatchReviewRequired("confirmation_evidence_changed")

    @staticmethod
    def _existing_matches(connection, existing, row, snapshot):
        if (existing["owner_id"] != row["team_id"] or existing["submission_id"] != row["submission_id"]
                or existing["submission_sha256"] != row["submission_sha256"]):
            return False
        for key in ("case_set_version", "case_set_digest", "runtime_image_digest", "validator_image_digest",
                    "protocol_version", "protocol_config_hash", "feedback_policy"):
            if existing[key] != snapshot[key]:
                return False
        cases = [case["case_snapshot_id"] for case in connection.execute("SELECT case_snapshot_id "
            "FROM evaluation_case_runs WHERE evaluation_id = ? ORDER BY case_ordinal", (existing["evaluation_id"],)).fetchall()]
        return cases == snapshot["case_ids"] and existing["total_cases"] == len(cases)

    def _block(self, team, code):
        with self.finals.locked() as connection:
            changed = connection.execute("UPDATE final_dispatch_outbox SET state = 'blocked', reason_code = ?, "
                "updated_at = ? WHERE competition_id = ? AND team_id = ? AND state = 'pending'",
                (code, self.finals.clock().isoformat(), self.competition, team))
            if changed.rowcount:
                self.finals._audit(connection, "final-dispatch", "system", "block_final_dispatch", team,
                    {"reason_code": code})

    def dispatch_one(self, team):
        """One transactional queue insertion. This method never invokes a runner."""
        if not self.enabled:
            return "disabled"
        try:
            with self.finals.locked() as connection:
                row = connection.execute("SELECT * FROM final_dispatch_outbox WHERE competition_id = ? "
                    "AND team_id = ?", (self.competition, team)).fetchone()
                if not row:
                    return "absent"
                if row["state"] != "pending":
                    return row["state"]
                snapshot, digest = self._plan(connection)
                if row["configuration_digest"] != digest or json.loads(row["configuration_json"]) != snapshot:
                    raise DispatchReviewRequired("confirmed_configuration_changed")
                self._verify_confirmation(connection, row)
                existing = connection.execute("SELECT * FROM full_evaluations WHERE submission_id = ? AND kind = 'official'",
                    (row["submission_id"],)).fetchone()
                created = False
                if existing:
                    if not self._existing_matches(connection, existing, row, snapshot):
                        raise DispatchReviewRequired("existing_evaluation_mismatch")
                    # Completed, cancelled and system_error records are adopted, never reset.
                    evaluation_id = existing["evaluation_id"]
                else:
                    if connection.execute("SELECT 1 FROM full_evaluations WHERE owner_id = ? AND "
                            "status IN ('queued', 'preparing', 'evaluating', 'finalizing')", (team,)).fetchone():
                        raise DispatchReviewRequired("other_evaluation_active")
                    if not self.finals.evaluations.readiness(connection=connection)["ready"]:
                        return "waiting_for_readiness"
                    with self._creation_scope(connection, row):
                        result, created = self.finals.evaluations.create(row["submission_id"], row["idempotency_key"],
                            team, _connection=connection)
                    evaluation_id = result["evaluation_id"]
                now = self.finals.clock().isoformat()
                connection.execute("UPDATE final_dispatch_outbox SET state = 'dispatched', evaluation_id = ?, "
                    "configuration_digest = ?, reason_code = NULL, dispatched_at = ?, updated_at = ? "
                    "WHERE competition_id = ? AND team_id = ? AND state = 'pending'",
                    (evaluation_id, digest, now, now, self.competition, team))
                self.finals._audit(connection, "final-dispatch", "system", "dispatch_confirmed_final", team,
                    {"evaluation_id": evaluation_id, "configuration_digest": digest, "created": created})
            return "dispatched"
        except DispatchReviewRequired as error:
            # Plan-wide problems pause the queue; they do not invalidate confirmations.
            if str(error) in {"automatic_dispatch_disabled", "current_live_qualification_required",
                    "executor_no_retry_preflight_required", "configuration_approval_required", "configuration_changed",
                    "hidden_feedback_required", "pinned_configuration_changed"}:
                return str(error)
            self._block(team, str(error))
            return "blocked"
        except EvaluationUnavailable:
            # No commit has made a job visible: retrying this *handoff* cannot repeat paid execution.
            return "waiting_for_readiness"
        except Exception:
            # Rollback has completed before recording a durable review gate. No blind automatic retry.
            self._block(team, "queue_insert_failed")
            return "blocked"

    def tick(self, *, limit=16):
        if not self.enabled:
            return {"status": "disabled", "reconciled": 0, "dispatched": 0}
        if not self._current_policy():
            return {"status": "current_live_qualification_required", "reconciled": 0, "dispatched": 0}
        reconciled = self.reconcile_confirmations()
        with self.store._connect() as connection:
            teams = [row["team_id"] for row in connection.execute("SELECT team_id FROM final_dispatch_outbox "
                "WHERE competition_id = ? AND state = 'pending' ORDER BY created_at, team_id LIMIT ?",
                (self.competition, limit)).fetchall()]
        dispatched = 0
        status = "idle"
        for team in teams:
            status = self.dispatch_one(team)
            dispatched += int(status == "dispatched")
            if status not in {"dispatched", "blocked", "absent"}:
                break
        return {"status": status, "reconciled": reconciled, "dispatched": dispatched}


class FinalDispatchLoop:
    """A restart-safe outbox pump, independent of request/participant lifetimes."""
    def __init__(self, dispatch, *, poll_seconds=5):
        if poll_seconds <= 0:
            raise ValueError("Dispatch poll interval must be positive")
        self.dispatch = dispatch
        self.poll_seconds = poll_seconds
        self.stop_event = threading.Event()
        self.thread = None
        self.last_status = None

    def start(self):
        if self.dispatch.enabled and self.thread is None:
            self.thread = threading.Thread(target=self._run, name="final-dispatch-outbox", daemon=True)
            self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            try:
                status = self.dispatch.tick()["status"]
            except Exception:
                # Do not put SQL, credentials, paths or exception text in web logs.
                status = "reconciliation_requires_review"
            if status != self.last_status and status not in {"idle", "dispatched", "absent", "disabled"}:
                print("Final dispatch queue status: " + status, flush=True)
            self.last_status = status
            self.stop_event.wait(self.poll_seconds)

    def shutdown(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()
