"""Relational persistence for participant accounts and paper-style teams."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from backend.database import (
    DatabaseIntegrityError,
    RelationalDatabase,
)


MAX_TEAM_MEMBERS = 5
DEFAULT_COMPETITION_ID = "buildbench-icse-2027"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AccountError(ValueError):
    """Base class for participant-safe account errors."""


class AccountValidationError(AccountError):
    pass


class AccountConflict(AccountError):
    pass


class AccountNotFound(AccountError):
    pass


class AccountLocked(AccountError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def normalize_text(value: object, label: str, *, maximum: int) -> str:
    normalized = " ".join(
        unicodedata.normalize("NFKC", str(value or "")).strip().split()
    )
    if not normalized:
        raise AccountValidationError(f"{label} is required.")
    if len(normalized) > maximum:
        raise AccountValidationError(f"{label} is too long.")
    return normalized


def normalize_email(
    value: object,
    *,
    label: str = "Email",
) -> tuple[str, str]:
    display = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not display:
        raise AccountValidationError(f"{label} is required.")
    if len(display) > 254 or not EMAIL_PATTERN.fullmatch(display):
        raise AccountValidationError(
            f"Enter a valid {label.casefold()} address."
        )
    return display, display.casefold()


def normalize_team_name(value: object) -> tuple[str, str]:
    display = normalize_text(value, "Team name", maximum=100)
    return display, display.casefold()


def _public_user(row: Any) -> dict[str, object]:
    return {
        "user_id": row["user_id"],
        "name": row["name"],
        "email": row["email"],
        "institutional_email": row["institutional_email"],
        "institution": row["institution"],
        "role": row["role"],
        "status": row["status"],
        "email_verified": bool(row["email_verified_at"]),
    }


def _public_member(row: Any) -> dict[str, object]:
    return {
        "member_id": row["member_id"],
        "name": row["name"],
        "email": row["email"],
        "institutional_email": row["institutional_email"],
        "institution": row["institution"],
        "is_captain": bool(row["is_captain"]),
        "display_order": int(row["display_order"]),
    }


class AccountStore:
    """Durable account store for the one-server competition platform."""

    def __init__(
        self,
        database_path: Path | str,
        *,
        competition_id: str = DEFAULT_COMPETITION_ID,
    ):
        self.database = RelationalDatabase(database_path)
        self.database_path = self.database.database_path
        self.database_url = self.database.database_url
        self.competition_id = normalize_text(
            competition_id,
            "Competition ID",
            maximum=100,
        )
        self._schema_path = (
            Path(__file__).resolve().parent / "schema" / "accounts-v1.sql"
        )
        self._init_lock = threading.Lock()
        self._initialize()

    def _connect(self) -> Any:
        return self.database.connect()

    def _initialize(self) -> None:
        with self._init_lock:
            if self.database.is_postgres:
                schema = (
                    Path(__file__).resolve().parent
                    / "schema"
                    / "postgres-v1.sql"
                ).read_text(encoding="utf-8")
                with self._connect() as connection:
                    connection.executescript(schema)
                return
            schema = self._schema_path.read_text(encoding="utf-8")
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                connection.executescript(schema)
                self._migrate_institutional_email(connection)

    @staticmethod
    def _migrate_institutional_email(
        connection: Any,
    ) -> None:
        """Upgrade existing v1 account databases without losing rosters."""
        user_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(users)")
        }
        member_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(team_members)")
        }
        connection.execute("BEGIN IMMEDIATE")
        try:
            if "institutional_email" not in user_columns:
                connection.execute(
                    "ALTER TABLE users ADD COLUMN institutional_email TEXT"
                )
            if "institutional_email_normalized" not in user_columns:
                connection.execute(
                    "ALTER TABLE users ADD COLUMN "
                    "institutional_email_normalized TEXT"
                )
            if "institutional_email" not in member_columns:
                connection.execute(
                    "ALTER TABLE team_members ADD COLUMN "
                    "institutional_email TEXT"
                )
            if "institutional_email_normalized" not in member_columns:
                connection.execute(
                    "ALTER TABLE team_members ADD COLUMN "
                    "institutional_email_normalized TEXT"
                )
            connection.execute(
                """
                UPDATE users
                SET institutional_email = email,
                    institutional_email_normalized = email_normalized
                WHERE institutional_email IS NULL
                   OR institutional_email = ''
                   OR institutional_email_normalized IS NULL
                   OR institutional_email_normalized = ''
                """
            )
            connection.execute(
                """
                UPDATE team_members
                SET institutional_email = email,
                    institutional_email_normalized = email_normalized
                WHERE institutional_email IS NULL
                   OR institutional_email = ''
                   OR institutional_email_normalized IS NULL
                   OR institutional_email_normalized = ''
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    team_members_competition_institutional_email
                ON team_members(
                    competition_id,
                    institutional_email_normalized
                )
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO account_schema_versions(
                    version,
                    applied_at
                ) VALUES (2, ?)
                """,
                (utc_now(),),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @staticmethod
    def _audit(
        connection: Any,
        *,
        actor_user_id: str | None,
        action: str,
        target_type: str,
        target_id: str,
        details: dict[str, object] | None = None,
        created_at: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO account_audit_events(
                actor_user_id, action, target_type, target_id,
                details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                actor_user_id,
                action,
                target_type,
                target_id,
                json.dumps(
                    details or {},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                created_at or utc_now(),
            ),
        )

    @staticmethod
    def _raise_integrity(error: Exception) -> None:
        message = str(error).casefold()
        if (
            "teams.competition_id, teams.name_normalized" in message
            or "teams_competition_name_unique" in message
        ):
            raise AccountConflict(
                "That team name is already registered for this competition."
            ) from error
        if (
            "users.email_normalized" in message
            or "users_email_normalized_unique" in message
            or "users_school_email_normalized_unique" in message
        ):
            raise AccountConflict(
                "That school email is already registered."
            ) from error
        if (
            "team_members.competition_id, "
            "team_members.institutional_email_normalized"
            in message
            or "team_members_competition_school_email_unique" in message
        ):
            raise AccountConflict(
                "That school email is already registered for this "
                "competition."
            ) from error
        if (
            "team_members.competition_id, team_members.email_normalized"
            in message
            or "team_members_competition_email_unique" in message
        ):
            raise AccountConflict(
                "That school email is already registered for this competition."
            ) from error
        if "team_members.team_id, team_members.email_normalized" in message:
            raise AccountConflict(
                "A school email cannot appear twice in one team."
            ) from error
        raise AccountConflict("The account or team conflicts with existing data.") from error

    @staticmethod
    def _normalized_member(
        payload: dict[str, object],
    ) -> dict[str, str]:
        if not isinstance(payload, dict):
            raise AccountValidationError("Each team member must be an object.")
        email, email_normalized = normalize_email(payload.get("email"))
        institutional_email, institutional_email_normalized = normalize_email(
            payload.get("institutional_email"),
            label="School email",
        )
        return {
            "name": normalize_text(
                payload.get("name"),
                "Member name",
                maximum=100,
            ),
            "email": email,
            "email_normalized": email_normalized,
            "institutional_email": institutional_email,
            "institutional_email_normalized": (
                institutional_email_normalized
            ),
            "institution": normalize_text(
                payload.get("institution"),
                "Member institution",
                maximum=200,
            ),
        }

    def create_registration(
        self,
        *,
        captain: dict[str, object],
        team_name: object,
        members: Sequence[dict[str, object]],
        password_hash: str,
        accept_rules: bool,
    ) -> dict[str, object]:
        if not isinstance(captain, dict):
            raise AccountValidationError("Captain details are required.")
        if not accept_rules:
            raise AccountValidationError(
                "You must accept the competition rules."
            )
        if len(members) > MAX_TEAM_MEMBERS - 1:
            raise AccountValidationError(
                f"A team may contain at most {MAX_TEAM_MEMBERS} members."
            )
        captain_email, captain_email_normalized = normalize_email(
            captain.get("email")
        )
        (
            captain_institutional_email,
            captain_institutional_email_normalized,
        ) = normalize_email(
            captain.get("institutional_email"),
            label="School email",
        )
        captain_member = {
            "name": normalize_text(
                captain.get("name"),
                "Captain name",
                maximum=100,
            ),
            "email": captain_email,
            "email_normalized": captain_email_normalized,
            "institutional_email": captain_institutional_email,
            "institutional_email_normalized": (
                captain_institutional_email_normalized
            ),
            "institution": normalize_text(
                captain.get("institution"),
                "Captain institution",
                maximum=200,
            ),
        }
        normalized_members = [
            self._normalized_member(dict(member)) for member in members
        ]
        all_emails = [
            captain_email_normalized,
            *(member["email_normalized"] for member in normalized_members),
        ]
        if len(set(all_emails)) != len(all_emails):
            raise AccountConflict(
                "A member email cannot appear twice in one team."
            )
        all_institutional_emails = [
            captain_institutional_email_normalized,
            *(
                member["institutional_email_normalized"]
                for member in normalized_members
            ),
        ]
        if len(set(all_institutional_emails)) != len(
            all_institutional_emails
        ):
            raise AccountConflict(
                "A school email cannot appear twice in one team."
            )
        display_team_name, normalized_team_name = normalize_team_name(team_name)
        if not password_hash:
            raise AccountValidationError("Password hash is required.")

        now = utc_now()
        user_id = _new_id("USR")
        team_id = _new_id("TEAM")
        registration_id = _new_id("REG")
        try:
            with self._transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO users(
                        user_id, name, email, email_normalized,
                        institutional_email,
                        institutional_email_normalized, institution,
                        password_hash, role, status, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?,
                        'participant', 'active', ?, ?
                    )
                    """,
                    (
                        user_id,
                        captain_member["name"],
                        captain_member["email"],
                        captain_member["email_normalized"],
                        captain_member["institutional_email"],
                        captain_member["institutional_email_normalized"],
                        captain_member["institution"],
                        password_hash,
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO teams(
                        team_id, competition_id, name, name_normalized,
                        captain_user_id, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        team_id,
                        self.competition_id,
                        display_team_name,
                        normalized_team_name,
                        user_id,
                        now,
                        now,
                    ),
                )
                for index, member in enumerate(
                    [captain_member, *normalized_members],
                    start=1,
                ):
                    connection.execute(
                        """
                        INSERT INTO team_members(
                            member_id, team_id, competition_id, name, email,
                            email_normalized, institutional_email,
                            institutional_email_normalized, institution,
                            is_captain, display_order, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            _new_id("MEM"),
                            team_id,
                            self.competition_id,
                            member["name"],
                            member["email"],
                            member["email_normalized"],
                            member["institutional_email"],
                            member["institutional_email_normalized"],
                            member["institution"],
                            1 if index == 1 else 0,
                            index,
                            now,
                            now,
                        ),
                    )
                connection.execute(
                    """
                    INSERT INTO competition_registrations(
                        registration_id, competition_id, team_id,
                        accepted_rules_at, registered_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        registration_id,
                        self.competition_id,
                        team_id,
                        now,
                        now,
                    ),
                )
                self._audit(
                    connection,
                    actor_user_id=user_id,
                    action="register_team",
                    target_type="team",
                    target_id=team_id,
                    details={"member_count": 1 + len(normalized_members)},
                    created_at=now,
                )
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as error:
            self._raise_integrity(error)
        return self.context_for_user(user_id)

    def create_or_update_admin(
        self,
        *,
        name: object,
        email: object,
        institution: object,
        password_hash: str,
    ) -> dict[str, object]:
        """Provision a standalone administrator without a competition team."""
        display_email, normalized_email = normalize_email(email)
        display_name = normalize_text(name, "Administrator name", maximum=100)
        display_institution = normalize_text(
            institution,
            "Administrator institution",
            maximum=200,
        )
        if not password_hash:
            raise AccountValidationError("Password hash is required.")
        now = utc_now()
        try:
            with self._transaction() as connection:
                existing = connection.execute(
                    "SELECT user_id, role FROM users WHERE email_normalized = ?",
                    (normalized_email,),
                ).fetchone()
                if existing is not None and existing["role"] != "admin":
                    raise AccountConflict(
                        "That email belongs to a participant account."
                    )
                if existing is None:
                    user_id = _new_id("USR")
                    action = "create_admin"
                    connection.execute(
                        """
                        INSERT INTO users(
                            user_id, name, email, email_normalized,
                            institutional_email,
                            institutional_email_normalized, institution,
                            password_hash, role, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, '', '', ?, ?, 'admin', 'active', ?, ?)
                        """,
                        (
                            user_id,
                            display_name,
                            display_email,
                            normalized_email,
                            display_institution,
                            password_hash,
                            now,
                            now,
                        ),
                    )
                else:
                    user_id = str(existing["user_id"])
                    action = "rotate_admin_credentials"
                    connection.execute(
                        """
                        UPDATE users
                        SET name = ?, email = ?, institution = ?,
                            password_hash = ?, status = 'active', updated_at = ?
                        WHERE user_id = ? AND role = 'admin'
                        """,
                        (
                            display_name,
                            display_email,
                            display_institution,
                            password_hash,
                            now,
                            user_id,
                        ),
                    )
                    connection.execute(
                        """
                        UPDATE sessions SET revoked_at = ?
                        WHERE user_id = ? AND revoked_at IS NULL
                        """,
                        (now, user_id),
                    )
                self._audit(
                    connection,
                    actor_user_id=user_id,
                    action=action,
                    target_type="user",
                    target_id=user_id,
                    details={"role": "admin"},
                    created_at=now,
                )
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as error:
            self._raise_integrity(error)
        return self.context_for_user(user_id)

    def record_registration_failure(
        self,
        *,
        http_status: int,
        error_category: object,
        error_message: object,
        request_id: object,
        team_name: object = "",
        email_hint: object = "",
        client_fingerprint: object = "",
    ) -> None:
        """Persist a privacy-minimized server-side registration failure."""
        status = int(http_status)
        if status < 400 or status > 599:
            raise AccountValidationError("Failure status must be 4xx or 5xx.")
        category = normalize_text(error_category, "Error category", maximum=40)
        message = normalize_text(error_message, "Error message", maximum=300)
        safe_request_id = normalize_text(request_id, "Request ID", maximum=100)
        safe_team_name = " ".join(str(team_name or "").strip().split())[:100]
        safe_email_hint = str(email_hint or "").strip()[:254]
        safe_fingerprint = str(client_fingerprint or "").strip()[:128]
        occurred_at = utc_now()
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=90)
        ).replace(microsecond=0).isoformat()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO registration_failure_events(
                    failure_id, competition_id, occurred_at, http_status,
                    error_category, error_message, request_id, team_name,
                    email_hint, client_fingerprint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id("FAIL"),
                    self.competition_id,
                    occurred_at,
                    status,
                    category,
                    message,
                    safe_request_id,
                    safe_team_name,
                    safe_email_hint,
                    safe_fingerprint,
                ),
            )
            connection.execute(
                """
                DELETE FROM registration_failure_events
                WHERE competition_id = ? AND occurred_at < ?
                """,
                (self.competition_id, cutoff),
            )

    def admin_registrations(
        self,
        *,
        actor_user_id: str,
        limit: int = 100,
        offset: int = 0,
        excluded_team_ids: Sequence[str] = (),
    ) -> dict[str, object]:
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        hidden_team_ids = tuple(
            str(team_id).strip()
            for team_id in excluded_team_ids
            if str(team_id).strip()
        )
        hidden_placeholders = ", ".join("?" for _ in hidden_team_ids)
        hidden_clause = (
            f" AND t.team_id NOT IN ({hidden_placeholders})"
            if hidden_team_ids
            else ""
        )
        with self._transaction() as connection:
            rows = connection.execute(
                f"""
                SELECT cr.registration_id, cr.registered_at,
                       t.team_id, t.name AS team_name, t.status AS team_status,
                       t.members_locked_at,
                       u.user_id AS captain_user_id,
                       u.name AS captain_name, u.email AS captain_email,
                       u.institutional_email AS captain_institutional_email,
                       u.institution AS captain_institution
                FROM competition_registrations cr
                JOIN teams t ON t.team_id = cr.team_id
                JOIN users u ON u.user_id = t.captain_user_id
                WHERE cr.competition_id = ?{hidden_clause}
                ORDER BY cr.registered_at DESC, cr.registration_id DESC
                LIMIT ? OFFSET ?
                """,
                (
                    self.competition_id,
                    *hidden_team_ids,
                    safe_limit,
                    safe_offset,
                ),
            ).fetchall()
            total_teams = int(
                connection.execute(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM competition_registrations cr
                    JOIN teams t ON t.team_id = cr.team_id
                    WHERE cr.competition_id = ?{hidden_clause}
                    """,
                    (self.competition_id, *hidden_team_ids),
                ).fetchone()["count"]
            )
            total_participants = int(
                connection.execute(
                    f"""
                    SELECT COUNT(*) AS count
                    FROM team_members tm
                    JOIN teams t ON t.team_id = tm.team_id
                    WHERE tm.competition_id = ?{hidden_clause}
                    """,
                    (self.competition_id, *hidden_team_ids),
                ).fetchone()["count"]
            )
            registrations: list[dict[str, object]] = []
            for row in rows:
                members = connection.execute(
                    """
                    SELECT * FROM team_members
                    WHERE team_id = ? ORDER BY display_order
                    """,
                    (row["team_id"],),
                ).fetchall()
                registrations.append(
                    {
                        "registration_id": row["registration_id"],
                        "registered_at": row["registered_at"],
                        "team": {
                            "team_id": row["team_id"],
                            "name": row["team_name"],
                            "status": row["team_status"],
                            "members_locked": bool(row["members_locked_at"]),
                        },
                        "captain": {
                            "user_id": row["captain_user_id"],
                            "name": row["captain_name"],
                            "email": row["captain_email"],
                            "institutional_email": (
                                row["captain_institutional_email"] or ""
                            ),
                            "institution": row["captain_institution"],
                        },
                        "members": [_public_member(member) for member in members],
                    }
                )
            self._audit(
                connection,
                actor_user_id=actor_user_id,
                action="view_registrations",
                target_type="competition",
                target_id=self.competition_id,
                details={
                    "limit": safe_limit,
                    "offset": safe_offset,
                    "excluded_team_count": len(hidden_team_ids),
                },
            )
        return {
            "competition_id": self.competition_id,
            "totals": {
                "teams": total_teams,
                "participants": total_participants,
            },
            "registrations": registrations,
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def admin_registration_failures(
        self,
        *,
        actor_user_id: str,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, object]:
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT failure_id, occurred_at, http_status, error_category,
                       error_message, request_id, team_name, email_hint,
                       client_fingerprint
                FROM registration_failure_events
                WHERE competition_id = ?
                ORDER BY occurred_at DESC, failure_id DESC
                LIMIT ? OFFSET ?
                """,
                (self.competition_id, safe_limit, safe_offset),
            ).fetchall()
            total = int(
                connection.execute(
                    """
                    SELECT COUNT(*) AS count FROM registration_failure_events
                    WHERE competition_id = ?
                    """,
                    (self.competition_id,),
                ).fetchone()["count"]
            )
            self._audit(
                connection,
                actor_user_id=actor_user_id,
                action="view_registration_failures",
                target_type="competition",
                target_id=self.competition_id,
                details={"limit": safe_limit, "offset": safe_offset},
            )
        return {
            "competition_id": self.competition_id,
            "total": total,
            "failures": [dict(row) for row in rows],
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def context_for_user(self, user_id: str) -> dict[str, object]:
        with self._connect() as connection:
            user = connection.execute(
                "SELECT * FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if user is None or user["status"] != "active":
                raise AccountNotFound("Account not found.")
            if user["role"] == "admin":
                return {"user": _public_user(user), "team": None}
            team = connection.execute(
                """
                SELECT * FROM teams
                WHERE competition_id = ? AND captain_user_id = ?
                """,
                (self.competition_id, user_id),
            ).fetchone()
            if team is None:
                raise AccountNotFound("Team not found.")
            members = connection.execute(
                """
                SELECT * FROM team_members
                WHERE team_id = ?
                ORDER BY display_order
                """,
                (team["team_id"],),
            ).fetchall()
            return {
                "user": _public_user(user),
                "team": {
                    "team_id": team["team_id"],
                    "competition_id": team["competition_id"],
                    "name": team["name"],
                    "status": team["status"],
                    "members_locked": bool(team["members_locked_at"]),
                    "members_locked_at": team["members_locked_at"],
                    "members": [_public_member(member) for member in members],
                },
            }

    def public_member_names(self, team_id: str) -> list[str]:
        """Return the display names that may appear on the public leaderboard."""
        with self._connect() as connection:
            team = connection.execute(
                """
                SELECT team_id FROM teams
                WHERE competition_id = ? AND team_id = ? AND status = 'active'
                """,
                (self.competition_id, team_id),
            ).fetchone()
            if team is None:
                return []
            rows = connection.execute(
                """
                SELECT name FROM team_members
                WHERE team_id = ?
                ORDER BY display_order
                """,
                (team_id,),
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def credential_by_email(self, email: object) -> dict[str, object] | None:
        _, normalized = normalize_email(email)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT user_id, password_hash, status
                FROM users
                WHERE email_normalized = ? OR institutional_email_normalized = ?
                """,
                (normalized, normalized),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def _captain_team(
        self,
        connection: Any,
        *,
        user_id: str,
        team_id: str | None = None,
    ) -> Any:
        query = """
            SELECT * FROM teams
            WHERE competition_id = ? AND captain_user_id = ?
        """
        parameters: list[object] = [self.competition_id, user_id]
        if team_id is not None:
            query += " AND team_id = ?"
            parameters.append(team_id)
        team = connection.execute(query, tuple(parameters)).fetchone()
        if team is None:
            raise AccountNotFound("Team not found.")
        return team

    @staticmethod
    def _require_unlocked(team: Any) -> None:
        if team["members_locked_at"]:
            raise AccountLocked("The team roster is locked.")

    def update_team_name(
        self,
        *,
        user_id: str,
        team_id: str,
        name: object,
    ) -> dict[str, object]:
        display, normalized = normalize_team_name(name)
        now = utc_now()
        try:
            with self._transaction() as connection:
                team = self._captain_team(
                    connection,
                    user_id=user_id,
                    team_id=team_id,
                )
                self._require_unlocked(team)
                connection.execute(
                    """
                    UPDATE teams SET name = ?, name_normalized = ?, updated_at = ?
                    WHERE team_id = ?
                    """,
                    (display, normalized, now, team_id),
                )
                self._audit(
                    connection,
                    actor_user_id=user_id,
                    action="update_team",
                    target_type="team",
                    target_id=team_id,
                    created_at=now,
                )
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as error:
            self._raise_integrity(error)
        return self.context_for_user(user_id)["team"]  # type: ignore[return-value]

    def add_member(
        self,
        *,
        user_id: str,
        team_id: str,
        member: dict[str, object],
    ) -> dict[str, object]:
        normalized = self._normalized_member(member)
        now = utc_now()
        member_id = _new_id("MEM")
        try:
            with self._transaction() as connection:
                team = self._captain_team(
                    connection,
                    user_id=user_id,
                    team_id=team_id,
                )
                self._require_unlocked(team)
                count = int(
                    connection.execute(
                        "SELECT COUNT(*) AS member_count FROM team_members WHERE team_id = ?",
                        (team_id,),
                    ).fetchone()["member_count"]
                )
                if count >= MAX_TEAM_MEMBERS:
                    raise AccountValidationError(
                        f"A team may contain at most {MAX_TEAM_MEMBERS} members."
                    )
                connection.execute(
                    """
                    INSERT INTO team_members(
                        member_id, team_id, competition_id, name, email,
                        email_normalized, institutional_email,
                        institutional_email_normalized, institution,
                        is_captain, display_order, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        member_id,
                        team_id,
                        self.competition_id,
                        normalized["name"],
                        normalized["email"],
                        normalized["email_normalized"],
                        normalized["institutional_email"],
                        normalized["institutional_email_normalized"],
                        normalized["institution"],
                        count + 1,
                        now,
                        now,
                    ),
                )
                self._audit(
                    connection,
                    actor_user_id=user_id,
                    action="add_team_member",
                    target_type="team_member",
                    target_id=member_id,
                    details={"team_id": team_id},
                    created_at=now,
                )
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as error:
            self._raise_integrity(error)
        return self.context_for_user(user_id)["team"]  # type: ignore[return-value]

    def update_member(
        self,
        *,
        user_id: str,
        team_id: str,
        member_id: str,
        member: dict[str, object],
    ) -> dict[str, object]:
        normalized = self._normalized_member(member)
        now = utc_now()
        try:
            with self._transaction() as connection:
                team = self._captain_team(
                    connection,
                    user_id=user_id,
                    team_id=team_id,
                )
                self._require_unlocked(team)
                existing = connection.execute(
                    """
                    SELECT * FROM team_members
                    WHERE team_id = ? AND member_id = ?
                    """,
                    (team_id, member_id),
                ).fetchone()
                if existing is None:
                    raise AccountNotFound("Team member not found.")
                if existing["is_captain"]:
                    raise AccountConflict(
                        "Captain details cannot be changed from the team roster."
                    )
                connection.execute(
                    """
                    UPDATE team_members
                    SET name = ?, email = ?, email_normalized = ?,
                        institutional_email = ?,
                        institutional_email_normalized = ?,
                        institution = ?, updated_at = ?
                    WHERE member_id = ?
                    """,
                    (
                        normalized["name"],
                        normalized["email"],
                        normalized["email_normalized"],
                        normalized["institutional_email"],
                        normalized["institutional_email_normalized"],
                        normalized["institution"],
                        now,
                        member_id,
                    ),
                )
                self._audit(
                    connection,
                    actor_user_id=user_id,
                    action="update_team_member",
                    target_type="team_member",
                    target_id=member_id,
                    details={"team_id": team_id},
                    created_at=now,
                )
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as error:
            self._raise_integrity(error)
        return self.context_for_user(user_id)["team"]  # type: ignore[return-value]

    def delete_member(
        self,
        *,
        user_id: str,
        team_id: str,
        member_id: str,
    ) -> dict[str, object]:
        now = utc_now()
        with self._transaction() as connection:
            team = self._captain_team(
                connection,
                user_id=user_id,
                team_id=team_id,
            )
            self._require_unlocked(team)
            existing = connection.execute(
                """
                SELECT * FROM team_members
                WHERE team_id = ? AND member_id = ?
                """,
                (team_id, member_id),
            ).fetchone()
            if existing is None:
                raise AccountNotFound("Team member not found.")
            if existing["is_captain"]:
                raise AccountConflict("The team captain cannot be removed.")
            connection.execute(
                "DELETE FROM team_members WHERE member_id = ?",
                (member_id,),
            )
            remaining = connection.execute(
                """
                SELECT member_id FROM team_members
                WHERE team_id = ? ORDER BY display_order
                """,
                (team_id,),
            ).fetchall()
            for order, row in enumerate(remaining, start=1):
                connection.execute(
                    """
                    UPDATE team_members
                    SET display_order = ?, updated_at = ?
                    WHERE member_id = ?
                    """,
                    (order, now, row["member_id"]),
                )
            self._audit(
                connection,
                actor_user_id=user_id,
                action="delete_team_member",
                target_type="team_member",
                target_id=member_id,
                details={"team_id": team_id},
                created_at=now,
            )
        return self.context_for_user(user_id)["team"]  # type: ignore[return-value]

    def create_session(
        self,
        *,
        user_id: str,
        token_hash: str,
        idle_seconds: int,
        absolute_seconds: int,
    ) -> dict[str, str]:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        session_id = _new_id("SES")
        idle_expiry = (
            now_dt + timedelta(seconds=idle_seconds)
        ).isoformat()
        absolute_expiry = (
            now_dt + timedelta(seconds=absolute_seconds)
        ).isoformat()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO sessions(
                    session_id, user_id, token_hash, created_at, last_used_at,
                    idle_expires_at, absolute_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    user_id,
                    token_hash,
                    now,
                    now,
                    idle_expiry,
                    absolute_expiry,
                ),
            )
            self._audit(
                connection,
                actor_user_id=user_id,
                action="create_session",
                target_type="session",
                target_id=session_id,
                created_at=now,
            )
        return {
            "session_id": session_id,
            "idle_expires_at": idle_expiry,
            "absolute_expires_at": absolute_expiry,
        }

    def session_for_token_hash(
        self,
        token_hash: str,
        *,
        idle_seconds: int,
    ) -> dict[str, object] | None:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT s.*, u.status AS user_status
                FROM sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.token_hash = ? AND s.revoked_at IS NULL
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if (
                row["user_status"] != "active"
                or row["idle_expires_at"] <= now
                or row["absolute_expires_at"] <= now
            ):
                connection.execute(
                    """
                    UPDATE sessions SET revoked_at = ?
                    WHERE session_id = ? AND revoked_at IS NULL
                    """,
                    (now, row["session_id"]),
                )
                return None
            next_idle = min(
                now_dt + timedelta(seconds=idle_seconds),
                datetime.fromisoformat(row["absolute_expires_at"]),
            ).isoformat()
            connection.execute(
                """
                UPDATE sessions
                SET last_used_at = ?, idle_expires_at = ?
                WHERE session_id = ?
                """,
                (now, next_idle, row["session_id"]),
            )
            return dict(row)

    def revoke_session(self, session_id: str, *, actor_user_id: str) -> None:
        now = utc_now()
        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE sessions SET revoked_at = ?
                WHERE session_id = ? AND user_id = ? AND revoked_at IS NULL
                """,
                (now, session_id, actor_user_id),
            )
            self._audit(
                connection,
                actor_user_id=actor_user_id,
                action="revoke_session",
                target_type="session",
                target_id=session_id,
                created_at=now,
            )

    def audit_events(self) -> list[dict[str, object]]:
        with self._connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM account_audit_events ORDER BY audit_id"
                ).fetchall()
            ]

    def user_for_email(self, email: object) -> dict[str, object] | None:
        _, normalized = normalize_email(email, label="School email")
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM users
                WHERE status = 'active'
                  AND (email_normalized = ? OR institutional_email_normalized = ?)
                """,
                (normalized, normalized),
            ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def create_auth_token(
        self,
        *,
        user_id: str,
        purpose: str,
        token_hash: str,
        ttl_seconds: int,
    ) -> dict[str, str]:
        if purpose not in {"email_verification", "password_reset"}:
            raise AccountValidationError("Unsupported authentication token purpose.")
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()
        token_id = _new_id("TOK")
        with self._transaction() as connection:
            user = connection.execute(
                "SELECT user_id FROM users WHERE user_id = ? AND status = 'active'",
                (user_id,),
            ).fetchone()
            if user is None:
                raise AccountNotFound("Account not found.")
            connection.execute(
                """
                UPDATE auth_tokens SET consumed_at = ?
                WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL
                """,
                (now, user_id, purpose),
            )
            connection.execute(
                """
                INSERT INTO auth_tokens(
                    token_id, user_id, purpose, token_hash,
                    created_at, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (token_id, user_id, purpose, token_hash, now, expires_at),
            )
        return {
            "token_id": token_id,
            "expires_at": expires_at,
        }

    def confirm_email_verification(self, token_hash: str) -> bool:
        now = utc_now()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT token_id, user_id FROM auth_tokens
                WHERE token_hash = ?
                  AND purpose = 'email_verification'
                  AND consumed_at IS NULL
                  AND expires_at > ?
                """,
                (token_hash, now),
            ).fetchone()
            if row is None:
                return False
            cursor = connection.execute(
                """
                UPDATE auth_tokens SET consumed_at = ?
                WHERE token_id = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (now, row["token_id"], now),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE users
                SET email_verified_at = COALESCE(email_verified_at, ?), updated_at = ?
                WHERE user_id = ?
                """,
                (now, now, row["user_id"]),
            )
            self._audit(
                connection,
                actor_user_id=str(row["user_id"]),
                action="verify_email",
                target_type="user",
                target_id=str(row["user_id"]),
                created_at=now,
            )
        return True

    def reset_password(self, token_hash: str, password_hash: str) -> bool:
        now = utc_now()
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT token_id, user_id FROM auth_tokens
                WHERE token_hash = ?
                  AND purpose = 'password_reset'
                  AND consumed_at IS NULL
                  AND expires_at > ?
                """,
                (token_hash, now),
            ).fetchone()
            if row is None:
                return False
            cursor = connection.execute(
                """
                UPDATE auth_tokens SET consumed_at = ?
                WHERE token_id = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (now, row["token_id"], now),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE users SET password_hash = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (password_hash, now, row["user_id"]),
            )
            connection.execute(
                """
                UPDATE sessions SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (now, row["user_id"]),
            )
            self._audit(
                connection,
                actor_user_id=str(row["user_id"]),
                action="reset_password",
                target_type="user",
                target_id=str(row["user_id"]),
                created_at=now,
            )
        return True

    def enqueue_mail(
        self,
        *,
        recipient: str,
        template: str,
        subject: str,
        body_text: str,
    ) -> str:
        mail_id = _new_id("MAIL")
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO mail_outbox(
                    mail_id, recipient, template, subject, body_text,
                    status, attempt_count, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)
                """,
                (mail_id, recipient, template, subject, body_text, utc_now()),
            )
        return mail_id

    def pending_mail_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS pending_count FROM mail_outbox WHERE status = 'pending'"
            ).fetchone()
        return int(row["pending_count"] if row is not None else 0)
