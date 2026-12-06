"""Organizer-only metadata projection and verified original archive access.

Never expose record_json wholesale: it can contain private filesystem paths.
Authorization is enforced at the HTTP boundary before calling this service.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import BinaryIO

from backend.submissions import SUBMISSION_ID, SubmissionNotFound, SubmissionConflict
from backend.smoke_qualifications import is_confirmed


class ArchiveUnavailable(ValueError):
    pass


class AdminSubmissions:
    def __init__(self, submissions, accounts, audit_store):
        self.submissions = submissions
        self.accounts = accounts
        self.audit_store = audit_store

    def audit(self, actor: str, action: str, submission_id: str, **details) -> None:
        self.audit_store.audit(
            actor_id=actor, actor_role="admin" if actor else "unknown",
            action=f"agent_archive_{action}", target_type="submission",
            target_id=submission_id[:128], details=details,
        )

    @staticmethod
    def display_status(record, qualification):
        """A historical execution result must never imply current eligibility."""
        raw = record.get("status", "unknown")
        current = qualification.get("status")
        if qualification.get("eligible") is True:
            return "current_smoke_passed"
        if current in ("queued", "running"):
            return "current_smoke_" + current
        if current == "failed":
            return "infrastructure_error" if raw == "infrastructure_error" else "current_smoke_failed"
        if current == "legacy_passed":
            return "legacy_smoke_passed"
        if current == "needs_revalidation" or raw == "smoke_passed":
            return "needs_revalidation"
        return str(raw)

    def list(self, *, query="", status="", team_id="", limit=25, offset=0,
             qualifications=None, excluded_team_ids=()):
        if not 1 <= limit <= 100 or offset < 0 or len(query) > 200:
            raise ValueError("Invalid pagination or search query.")
        excluded = {str(value).strip() for value in excluded_team_ids if str(value).strip()}
        with self.accounts.database.connect() as connection:
            registered = {str(row["team_id"]): dict(row) for row in connection.execute(
                "SELECT DISTINCT t.team_id, t.name, t.status FROM competition_registrations cr "
                "JOIN teams t ON t.team_id = cr.team_id WHERE cr.competition_id = ?",
                (self.accounts.competition_id,)).fetchall() if str(row["team_id"]) not in excluded}
        teams = {key: str(row["name"]) for key, row in registered.items()}
        # Qualification-enabled deployments have an explicit competition scope.
        # Keep older isolated development callers compatible, but never infer a pass.
        records = [record for record in self.submissions.list()
                   if str(record.get("team_id") or record.get("owner_id") or "") not in excluded
                   and (qualifications is None or str(record.get("team_id") or record.get("owner_id") or "") in registered)]
        states, choices = {}, {}
        with self.audit_store._connect() as connection:
            if qualifications is not None:
                choices = {str(row["team_id"]): json.loads(row["snapshot_json"]) for row in connection.execute(
                    "SELECT team_id, snapshot_json FROM final_submission_choices WHERE competition_id = ?",
                    (self.accounts.competition_id,)).fetchall()}
            for record in records:
                states[record["id"]] = qualifications.describe(record, connection=connection) if qualifications else {
                    "eligible": False, "status": "unavailable"}
            confirmed = set()
            for record in records:
                owner = str(record.get("team_id") or record.get("owner_id") or "")
                choice = choices.get(owner)
                if (choice and choice.get("submission_id") == record["id"] and is_confirmed(choice)
                        and registered[owner]["status"] == "active" and states[record["id"]].get("eligible") is True
                        and choice.get("sha256") == record.get("sha256")):
                    try:
                        if choice.get("qualification_proof") == qualifications.proof(record, connection=connection):
                            confirmed.add(owner)
                    except SubmissionConflict:
                        # A concurrent attempt/evidence change must not certify an old choice.
                        states[record["id"]] = qualifications.describe(record, connection=connection)
        statuses = sorted({self.display_status(record, states[record["id"]]) for record in records})
        owners = {str(row.get("team_id") or row.get("owner_id") or "") for row in records}
        options = [{"id": owner, "name": teams.get(owner, owner or "Unknown team")}
                   for owner in sorted(owners, key=lambda owner: teams.get(owner, owner))]
        rows = []
        current_teams = set()
        for record in records:
            owner = str(record.get("team_id") or record.get("owner_id") or "")
            agent = record.get("agent") or {}
            qualification = states[record["id"]]
            if qualification.get("eligible") is True and registered.get(owner, {}).get("status") == "active":
                current_teams.add(owner)
            choice = choices.get(owner)
            selected = bool(choice and choice.get("submission_id") == record["id"])
            row = {
                "id": record["id"], "team_id": owner,
                "team_name": teams.get(owner, owner or "Unknown team"),
                "filename": record.get("filename", "agent-submission.zip"),
                "agent_name": agent.get("name", ""), "agent_version": agent.get("version", ""),
                "status": record.get("status", "unknown"), "bytes": record.get("bytes", 0),
                "sha256": record.get("sha256", ""), "created_at": record.get("created_at", ""),
                "display_status": self.display_status(record, qualification),
                "qualification": {key: qualification.get(key) for key in (
                    "eligible", "status", "reason", "contract_id", "environment", "model_mode", "historical_pass_retained")},
                "final_confirmation": "confirmed" if selected and owner in confirmed else "needs_reconfirmation" if selected else "unselected",
            }
            if status and row["display_status"] != status and row["status"] != status:
                continue
            if team_id and owner != team_id:
                continue
            haystack = " ".join(str(row[key]) for key in
                                ("id", "team_name", "agent_name", "agent_version", "filename"))
            if query.casefold() not in haystack.casefold():
                continue
            rows.append(row)
        return {"submissions": rows[offset:offset + limit], "total": len(rows),
                "limit": limit, "offset": offset, "teams": options, "statuses": statuses,
                "all_count": len(records), "team_count": len(owners),
                "summary": {"registered_teams": len(registered), "teams_with_uploads": len(owners),
                    "teams_with_current_smoke": len(current_teams), "teams_with_confirmed_final": len(confirmed),
                    "stored_uploads": len(records)},
                "scope": {"registered_team_ids": sorted(registered),
                    "qualification_enabled": qualifications is not None,
                    "hidden_team_count": len(excluded)}}

    def open_archive(self, submission_id: str, *, record=None) -> tuple[BinaryIO, int]:
        if not SUBMISSION_ID.fullmatch(submission_id):
            raise SubmissionNotFound("Submission not found.")
        # Internal callers can reuse a trusted record read in their transaction;
        # the path, regular-file, size and full archive hash checks still run.
        record = self.submissions.get(submission_id) if record is None else record
        if record.get("id") != submission_id:
            raise ArchiveUnavailable("The stored archive identity does not match.")
        root = self.submissions.submissions_root.resolve()
        directory = root / submission_id
        path = directory / "agent-submission.zip"
        if directory.is_symlink() or path.is_symlink() or path.resolve().parent != directory:
            raise ArchiveUnavailable("The stored archive is unavailable. Contact the platform maintainer.")
        stream = None
        try:
            stream = path.open("rb")
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise ArchiveUnavailable("The stored archive is not a regular file.")
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            if (digest.hexdigest() != record.get("sha256") or
                    metadata.st_size != int(record.get("bytes") or 0)):
                raise ArchiveUnavailable("Archive integrity verification failed. Contact the platform maintainer.")
            stream.seek(0)
            return stream, metadata.st_size
        except (OSError, ValueError):
            if stream is not None:
                stream.close()
            raise ArchiveUnavailable("The stored archive is missing, unreadable, or failed integrity verification.") from None
