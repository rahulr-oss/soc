import base64
from datetime import date, datetime, time, timedelta
import hashlib
import hmac
import json
import os
import secrets
from zoneinfo import ZoneInfo

import psycopg2

APP_TIMEZONE_NAME = os.environ.get("APP_TIMEZONE", "Asia/Kolkata")
DEFAULT_TOKEN_TTL_HOURS = int(os.environ.get("ADJUSTMENT_TOKEN_TTL_HOURS", "24"))

DAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

# 24-hour start and end times aligned with PERIOD_TIMINGS in app.py
PERIOD_TIME_WINDOWS = {
    1: (time(9, 30), time(10, 20)),
    2: (time(10, 20), time(11, 10)),
    3: (time(11, 20), time(12, 10)),
    4: (time(12, 10), time(13, 10)),  # Lunch break
    5: (time(13, 10), time(14, 0)),
    6: (time(14, 0), time(14, 50)),
    7: (time(15, 0), time(15, 50)),
    8: (time(15, 50), time(16, 30)),
}


class AdjustmentError(Exception):
    """Base domain error for class adjustment workflow."""


class ValidationError(AdjustmentError):
    """Raised when input parameters or timetable rules fail validation."""


class TokenSecurityError(AdjustmentError):
    """Raised when an action token is forged, malformed, expired, or already used."""


class TokenExpiredError(TokenSecurityError):
    """Raised when an action token or target class window has expired."""


class TokenAlreadyUsedError(TokenSecurityError):
    """Raised when a single-use action token is replayed after resolution."""

    def __init__(self, message: str, request_record: dict | None = None):
        super().__init__(message)
        self.request_record = request_record


class SlotConflictError(AdjustmentError):
    """Raised when a faculty member already holds a conflicting adjustment for that date & period."""


def get_local_now(now=None):
    """Return timezone-naive local datetime in APP_TIMEZONE (consistent with PostgreSQL TIMESTAMP)."""
    if now is not None:
        if now.tzinfo is not None:
            return now.astimezone(ZoneInfo(APP_TIMEZONE_NAME)).replace(tzinfo=None)
        return now
    return datetime.now(ZoneInfo(APP_TIMEZONE_NAME)).replace(tzinfo=None)


def generate_approval_token() -> str:
    """Return a 256-bit random, URL-safe approval token."""
    return secrets.token_urlsafe(32)


def ensure_adjustment_schema(db_conn):
    """Create/upgrade tables, constraints, and indexes for class adjustments."""
    with db_conn.cursor() as cursor:
        # Fail fast (5 s) instead of blocking indefinitely on concurrent DDL/DML locks.
        cursor.execute("SET lock_timeout = '5s';")

        cursor.execute(
            """
            ALTER TABLE faculty
            ADD COLUMN IF NOT EXISTS email TEXT;
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS class_adjustment_requests (
                id SERIAL PRIMARY KEY,
                request_uuid TEXT UNIQUE NOT NULL,
                requester_faculty_id TEXT NOT NULL
                    REFERENCES faculty(id) ON DELETE CASCADE,
                target_faculty_id TEXT NOT NULL
                    REFERENCES faculty(id) ON DELETE CASCADE,
                adjustment_date DATE NOT NULL,
                day_of_week TEXT NOT NULL,
                period INTEGER NOT NULL,
                subject_details TEXT NOT NULL,
                reason TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING_FACULTY',
                approval_token TEXT UNIQUE,
                accept_token_hash TEXT UNIQUE NOT NULL,
                reject_token_hash TEXT UNIQUE NOT NULL,
                token_expires_at TIMESTAMP NOT NULL,
                token_used_at TIMESTAMP,
                faculty_responded_at TIMESTAMP,
                faculty_response_message TEXT DEFAULT '',
                responded_by TEXT DEFAULT '',
                coordinator_reviewed_by TEXT,
                coordinator_reviewed_at TIMESTAMP,
                coordinator_note TEXT DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT chk_adj_distinct_faculty
                    CHECK (requester_faculty_id <> target_faculty_id),
                CONSTRAINT chk_adj_valid_period
                    CHECK (period BETWEEN 1 AND 8 AND period <> 4),
                CONSTRAINT chk_adj_valid_status
                    CHECK (
                        status IN (
                            'PENDING_FACULTY',
                            'FACULTY_ACCEPTED',
                            'FACULTY_REJECTED',
                            'APPROVED',
                            'COORDINATOR_REJECTED',
                            'EXPIRED',
                            'COMPLETED',
                            'REVOKED'
                        )
                    )
            );
            """
        )

        # Minimal schema extension for existing databases
        cursor.execute(
            """
            ALTER TABLE class_adjustment_requests
            ADD COLUMN IF NOT EXISTS approval_token TEXT UNIQUE,
            ADD COLUMN IF NOT EXISTS faculty_response_message TEXT DEFAULT '',
            ADD COLUMN IF NOT EXISTS responded_by TEXT DEFAULT '';
            """
        )

        # Give still-open requests created before this change their own token
        cursor.execute(
            """
            SELECT id FROM class_adjustment_requests
            WHERE status = 'PENDING_FACULTY' AND approval_token IS NULL;
            """
        )
        for row in cursor.fetchall():
            cursor.execute(
                "UPDATE class_adjustment_requests SET approval_token = %s WHERE id = %s;",
                (generate_approval_token(), row["id"]),
            )

        # Only rewrite the CHECK constraint when 'REVOKED' is missing.
        # Avoids a blocking ACCESS EXCLUSIVE lock on every app start.
        # Use dictionary-safe access because RealDictCursor returns dict-like rows.
        cursor.execute(
            """
            SELECT pg_get_constraintdef(oid) AS constraint_def
            FROM pg_constraint
            WHERE conname = 'chk_adj_valid_status'
              AND conrelid = 'class_adjustment_requests'::regclass;
            """
        )
        constraint_row = cursor.fetchone()
        constraint_def = ""
        if constraint_row is not None:
            if isinstance(constraint_row, dict):
                constraint_def = next(iter(constraint_row.values()), "") or ""
            else:
                constraint_def = constraint_row[0] or ""

        if constraint_row is None or "REVOKED" not in constraint_def.upper():
            cursor.execute(
                """
                ALTER TABLE class_adjustment_requests
                DROP CONSTRAINT IF EXISTS chk_adj_valid_status;

                ALTER TABLE class_adjustment_requests
                ADD CONSTRAINT chk_adj_valid_status
                    CHECK (
                        status IN (
                            'PENDING_FACULTY',
                            'FACULTY_ACCEPTED',
                            'FACULTY_REJECTED',
                            'APPROVED',
                            'COORDINATOR_REJECTED',
                            'EXPIRED',
                            'COMPLETED',
                            'REVOKED'
                        )
                    );
                """
            )

        cursor.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_req_target_date_period_active
            ON class_adjustment_requests (target_faculty_id, adjustment_date, period)
            WHERE status IN ('FACULTY_ACCEPTED', 'APPROVED');
            """
        )

        cursor.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_req_requester_date_period_active
            ON class_adjustment_requests (requester_faculty_id, adjustment_date, period)
            WHERE status IN ('FACULTY_ACCEPTED', 'APPROVED');
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS timetable_adjustments (
                id SERIAL PRIMARY KEY,
                request_id INTEGER UNIQUE NOT NULL
                    REFERENCES class_adjustment_requests(id) ON DELETE CASCADE,
                faculty_id TEXT NOT NULL
                    REFERENCES faculty(id) ON DELETE CASCADE,
                original_faculty_id TEXT NOT NULL
                    REFERENCES faculty(id) ON DELETE CASCADE,
                adjustment_date DATE NOT NULL,
                day_of_week TEXT NOT NULL,
                period INTEGER NOT NULL,
                subject_details TEXT NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_faculty_adjustment_date_period
                    UNIQUE (faculty_id, adjustment_date, period),
                CONSTRAINT uq_original_faculty_date_period
                    UNIQUE (original_faculty_id, adjustment_date, period)
            );
            """
        )

    db_conn.commit()


def _hash_secret(raw_secret: str) -> str:
    return hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(token_part: str) -> bytes:
    padding = "=" * (-len(token_part) % 4)
    return base64.urlsafe_b64decode(token_part + padding)


def sign_action_token(
    request_uuid: str,
    action: str,
    target_faculty_id: str,
    raw_secret: str,
    expires_at: datetime,
    secret_key: str,
) -> str:
    """Create an HMAC-SHA256 signed URL-safe token bound to request, action, target faculty, and expiry."""
    payload = {
        "v": 1,
        "req": request_uuid,
        "act": action,
        "tid": target_faculty_id,
        "sec": raw_secret,
        "exp": int(expires_at.timestamp()),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        secret_key.encode("utf-8"),
        f"class-adjustment-v1:{payload_b64}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_action_token(token: str, secret_key: str, now=None) -> dict:
    """Verify HMAC signature and token payload integrity."""
    if not token or "." not in token:
        raise TokenSecurityError("Malformed or invalid adjustment link.")

    parts = token.split(".")
    if len(parts) != 2:
        raise TokenSecurityError("Malformed or invalid adjustment link.")

    payload_b64, sig_b64 = parts
    expected_sig = hmac.new(
        secret_key.encode("utf-8"),
        f"class-adjustment-v1:{payload_b64}".encode("utf-8"),
        hashlib.sha256,
    ).digest()

    try:
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(actual_sig, expected_sig):
            raise TokenSecurityError("Invalid or tampered adjustment link signature.")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except TokenSecurityError:
        raise
    except Exception as exc:
        raise TokenSecurityError("Corrupted adjustment link payload.") from exc

    if (
        payload.get("v") != 1
        or payload.get("act") not in ("accept", "reject")
        or not payload.get("req")
        or not payload.get("tid")
        or not payload.get("sec")
        or not isinstance(payload.get("exp"), int)
    ):
        raise TokenSecurityError("Incomplete adjustment link payload.")

    current_dt = get_local_now(now)
    if int(current_dt.timestamp()) >= payload["exp"]:
        raise TokenExpiredError("This adjustment link has expired.")

    return payload


def get_period_window(adjustment_date: date, period: int):
    if period not in PERIOD_TIME_WINDOWS or period == 4:
        raise ValidationError("Selected period is invalid or is the Lunch break.")
    start_t, end_t = PERIOD_TIME_WINDOWS[period]
    return (
        datetime.combine(adjustment_date, start_t),
        datetime.combine(adjustment_date, end_t),
    )


def parse_adjustment_date(raw_date) -> date:
    if isinstance(raw_date, datetime):
        return raw_date.date()
    if isinstance(raw_date, date):
        return raw_date
    if isinstance(raw_date, str) and raw_date.strip():
        try:
            return date.fromisoformat(raw_date.strip())
        except ValueError as exc:
            raise ValidationError("Invalid date format. Expected YYYY-MM-DD.") from exc
    raise ValidationError("Adjustment date is required.")


def get_day_name(adj_date: date) -> str:
    day_name = DAY_NAMES[adj_date.weekday()]
    if day_name == "Sunday":
        raise ValidationError("Classes do not run on Sunday. Please choose Monday–Saturday.")
    return day_name


def cleanup_expired_adjustments(db_conn, now=None) -> int:
    """
    Delete temporary timetable adjustments whose class period has completed (expires_at <= now)
    and transition their parent requests to 'COMPLETED' so both faculty revert to original timetables.
    """
    current_dt = get_local_now(now)
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            DELETE FROM timetable_adjustments
            WHERE expires_at <= %s
            RETURNING request_id;
            """,
            (current_dt,),
        )
        deleted_rows = cursor.fetchall()
        deleted_req_ids = [r["request_id"] for r in deleted_rows]

        if deleted_req_ids:
            cursor.execute(
                """
                UPDATE class_adjustment_requests
                SET status = 'COMPLETED',
                    updated_at = %s
                WHERE id = ANY(%s)
                  AND status = 'APPROVED';
                """,
                (current_dt, deleted_req_ids),
            )

    db_conn.commit()
    return len(deleted_req_ids)


def expire_stale_requests(db_conn, now=None) -> dict:
    """Expire stale pending/unapproved requests and delete completed class adjustments."""
    current_dt = get_local_now(now)
    completed_count = cleanup_expired_adjustments(db_conn, now=current_dt)

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE class_adjustment_requests
            SET status = 'EXPIRED',
                updated_at = %s
            WHERE status = 'PENDING_FACULTY'
              AND token_expires_at <= %s;
            """,
            (current_dt, current_dt),
        )
        expired_pending = cursor.rowcount

        # Also expire FACULTY_ACCEPTED requests if the class window already passed before coordinator approval
        cursor.execute(
            """
            SELECT id, adjustment_date, period
            FROM class_adjustment_requests
            WHERE status = 'FACULTY_ACCEPTED';
            """
        )
        accepted_rows = cursor.fetchall()
        stale_accepted_ids = []
        for row in accepted_rows:
            _, class_end_dt = get_period_window(row["adjustment_date"], int(row["period"]))
            if class_end_dt <= current_dt:
                stale_accepted_ids.append(row["id"])

        if stale_accepted_ids:
            cursor.execute(
                """
                UPDATE class_adjustment_requests
                SET status = 'EXPIRED',
                    updated_at = %s
                WHERE id = ANY(%s);
                """,
                (current_dt, stale_accepted_ids),
            )

    db_conn.commit()
    return {
        "expired_pending": expired_pending,
        "expired_unapproved": len(stale_accepted_ids),
        "completed_adjustments": completed_count,
    }


def create_adjustment_request(
    requester_faculty_id: str,
    target_faculty_id: str,
    adjustment_date,
    period: int,
    secret_key: str,
    db_conn,
    reason: str = "",
    ttl_hours: int = DEFAULT_TOKEN_TTL_HOURS,
    now=None,
) -> dict:
    """
    Validate and create a temporary class takeover request from Faculty-1 to Faculty-2,
    returning the created request record along with signed single-use accept/reject tokens.
    """
    current_dt = get_local_now(now)
    expire_stale_requests(db_conn, now=current_dt)

    req_id = (requester_faculty_id or "").strip()
    tgt_id = (target_faculty_id or "").strip()
    if not req_id or not tgt_id:
        raise ValidationError("Both Requesting Faculty and Substitute Faculty must be selected.")
    if req_id == tgt_id:
        raise ValidationError("Requesting Faculty and Substitute Faculty must be different.")

    try:
        period_num = int(period)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Invalid period selected.") from exc

    adj_date = parse_adjustment_date(adjustment_date)
    day_of_week = get_day_name(adj_date)
    _, class_end_dt = get_period_window(adj_date, period_num)

    if class_end_dt <= current_dt:
        raise ValidationError("Cannot request an adjustment for a date and class slot that has already ended.")

    with db_conn.cursor() as cursor:
        cursor.execute("SELECT id, name, email FROM faculty WHERE id = %s;", (req_id,))
        requester = cursor.fetchone()
        if not requester:
            raise ValidationError("Requesting faculty member was not found.")

        cursor.execute("SELECT id, name, email FROM faculty WHERE id = %s;", (tgt_id,))
        target = cursor.fetchone()
        if not target:
            raise ValidationError("Substitute faculty member was not found.")

        # Verify Faculty-1 actually has an occupied class in that slot
        cursor.execute(
            """
            SELECT subject_details, is_occupied
            FROM timetable
            WHERE faculty_id = %s AND day = %s AND period = %s AND is_occupied = TRUE;
            """,
            (req_id, day_of_week, period_num),
        )
        req_slot = cursor.fetchone()
        if not req_slot:
            raise ValidationError(
                f"{requester['name']} does not have a scheduled class on {day_of_week} Period {period_num}."
            )

        # Ensure Faculty-1 has not already handed over this slot on this date
        cursor.execute(
            """
            SELECT id FROM timetable_adjustments
            WHERE original_faculty_id = %s AND adjustment_date = %s AND period = %s;
            """,
            (req_id, adj_date, period_num),
        )
        if cursor.fetchone():
            raise SlotConflictError(
                f"{requester['name']}'s class on {adj_date} Period {period_num} already has an approved adjustment."
            )

        # Ensure Faculty-2 is free in permanent timetable
        cursor.execute(
            """
            SELECT id FROM timetable
            WHERE faculty_id = %s AND day = %s AND period = %s AND is_occupied = TRUE;
            """,
            (tgt_id, day_of_week, period_num),
        )
        if cursor.fetchone():
            raise ValidationError(
                f"{target['name']} is already occupied in their permanent timetable on {day_of_week} Period {period_num}."
            )

        # Ensure Faculty-2 has no existing active/accepted adjustment on that date & period
        cursor.execute(
            """
            SELECT id FROM timetable_adjustments
            WHERE faculty_id = %s AND adjustment_date = %s AND period = %s;
            """,
            (tgt_id, adj_date, period_num),
        )
        if cursor.fetchone():
            raise SlotConflictError(
                f"{target['name']} already holds an active class adjustment on {adj_date} Period {period_num}."
            )

        cursor.execute(
            """
            SELECT id FROM class_adjustment_requests
            WHERE target_faculty_id = %s
              AND adjustment_date = %s
              AND period = %s
              AND status IN ('FACULTY_ACCEPTED', 'APPROVED');
            """,
            (tgt_id, adj_date, period_num),
        )
        if cursor.fetchone():
            raise SlotConflictError(
                f"{target['name']} already has an accepted/approved adjustment on {adj_date} Period {period_num}."
            )

        # Prevent duplicate open request for the exact same pair, date, and period
        cursor.execute(
            """
            SELECT id FROM class_adjustment_requests
            WHERE requester_faculty_id = %s
              AND target_faculty_id = %s
              AND adjustment_date = %s
              AND period = %s
              AND status = 'PENDING_FACULTY';
            """,
            (req_id, tgt_id, adj_date, period_num),
        )
        if cursor.fetchone():
            raise ValidationError(
                "A pending request already exists for this faculty member, date, and period."
            )

        request_uuid = secrets.token_urlsafe(16)
        approval_token = generate_approval_token()
        raw_accept_secret = secrets.token_urlsafe(32)
        raw_reject_secret = secrets.token_urlsafe(32)

        # Token expires at min(now + ttl_hours, class_end_dt)
        token_expires_at = min(current_dt + timedelta(hours=ttl_hours), class_end_dt)

        accept_token = sign_action_token(
            request_uuid=request_uuid,
            action="accept",
            target_faculty_id=tgt_id,
            raw_secret=raw_accept_secret,
            expires_at=token_expires_at,
            secret_key=secret_key,
        )
        reject_token = sign_action_token(
            request_uuid=request_uuid,
            action="reject",
            target_faculty_id=tgt_id,
            raw_secret=raw_reject_secret,
            expires_at=token_expires_at,
            secret_key=secret_key,
        )

        cursor.execute(
            """
            INSERT INTO class_adjustment_requests (
                request_uuid,
                requester_faculty_id,
                target_faculty_id,
                adjustment_date,
                day_of_week,
                period,
                subject_details,
                reason,
                status,
                approval_token,
                accept_token_hash,
                reject_token_hash,
                token_expires_at,
                created_at,
                updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING_FACULTY', %s, %s, %s, %s, %s, %s)
            RETURNING *;
            """,
            (
                request_uuid,
                req_id,
                tgt_id,
                adj_date,
                day_of_week,
                period_num,
                req_slot["subject_details"],
                (reason or "").strip(),
                approval_token,
                _hash_secret(raw_accept_secret),
                _hash_secret(raw_reject_secret),
                token_expires_at,
                current_dt,
                current_dt,
            ),
        )
        created = dict(cursor.fetchone())

    db_conn.commit()
    created["requester_name"] = requester["name"]
    created["requester_email"] = requester.get("email")
    created["target_name"] = target["name"]
    created["target_email"] = target.get("email")
    created["accept_token"] = accept_token
    created["reject_token"] = reject_token
    return created


def process_faculty_token_action(token: str, secret_key: str, db_conn, now=None) -> dict:
    """
    Resolve Faculty-2's signed single-use accept or reject link.
    Enforces signature verification, target binding, single-use replay prevention,
    expiry checks, and concurrent slot conflict protection.
    """
    current_dt = get_local_now(now)
    payload = verify_action_token(token, secret_key=secret_key, now=current_dt)
    request_uuid = payload["req"]
    action = payload["act"]
    token_target_id = payload["tid"]
    secret_hash = _hash_secret(payload["sec"])

    try:
        with db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT r.*,
                       req_f.name AS requester_name,
                       tgt_f.name AS target_name
                FROM class_adjustment_requests r
                JOIN faculty req_f ON req_f.id = r.requester_faculty_id
                JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
                WHERE r.request_uuid = %s
                FOR UPDATE OF r;
                """,
                (request_uuid,),
            )
            req_row = cursor.fetchone()
            if not req_row:
                db_conn.rollback()
                raise TokenSecurityError("Adjustment request not found.")

            # Anti-proxy check: token target must match stored target_faculty_id
            if req_row["target_faculty_id"] != token_target_id:
                db_conn.rollback()
                raise TokenSecurityError("Token target faculty mismatch.")

            # Constant-time verification against stored token digest
            expected_hash = (
                req_row["accept_token_hash"]
                if action == "accept"
                else req_row["reject_token_hash"]
            )
            if not hmac.compare_digest(secret_hash, expected_hash):
                db_conn.rollback()
                raise TokenSecurityError("Invalid action token credentials.")

            # Single-use check: once resolved or used, both accept and reject links become invalid
            if req_row["token_used_at"] is not None or req_row["status"] != "PENDING_FACULTY":
                db_conn.rollback()
                raise TokenAlreadyUsedError(
                    f"This request has already been resolved (status: {req_row['status']})."
                )

            # Expiry check
            _, class_end_dt = get_period_window(req_row["adjustment_date"], int(req_row["period"]))
            if current_dt >= req_row["token_expires_at"] or current_dt >= class_end_dt:
                cursor.execute(
                    """
                    UPDATE class_adjustment_requests
                    SET status = 'EXPIRED',
                        updated_at = %s
                    WHERE id = %s;
                    """,
                    (current_dt, req_row["id"]),
                )
                db_conn.commit()
                raise TokenExpiredError("This adjustment link has expired.")

            if action == "reject":
                cursor.execute(
                    """
                    UPDATE class_adjustment_requests
                    SET status = 'FACULTY_REJECTED',
                        token_used_at = %s,
                        faculty_responded_at = %s,
                        updated_at = %s
                    WHERE id = %s
                    RETURNING *;
                    """,
                    (current_dt, current_dt, current_dt, req_row["id"]),
                )
                updated = dict(cursor.fetchone())
                db_conn.commit()
                updated["requester_name"] = req_row["requester_name"]
                updated["target_name"] = req_row["target_name"]
                return updated

            # Action == 'accept': lock potentially conflicting accepted/approved slots
            cursor.execute(
                """
                SELECT id FROM class_adjustment_requests
                WHERE adjustment_date = %s
                  AND period = %s
                  AND status IN ('FACULTY_ACCEPTED', 'APPROVED')
                  AND (target_faculty_id = %s OR requester_faculty_id = %s)
                FOR UPDATE;
                """,
                (
                    req_row["adjustment_date"],
                    req_row["period"],
                    req_row["target_faculty_id"],
                    req_row["requester_faculty_id"],
                ),
            )
            if cursor.fetchone():
                db_conn.rollback()
                raise SlotConflictError(
                    "Cannot accept: another class adjustment already occupies this faculty member's date and period."
                )

            cursor.execute(
                """
                SELECT id FROM timetable_adjustments
                WHERE adjustment_date = %s
                  AND period = %s
                  AND (faculty_id = %s OR original_faculty_id = %s)
                FOR UPDATE;
                """,
                (
                    req_row["adjustment_date"],
                    req_row["period"],
                    req_row["target_faculty_id"],
                    req_row["requester_faculty_id"],
                ),
            )
            if cursor.fetchone():
                db_conn.rollback()
                raise SlotConflictError(
                    "Cannot accept: an approved class adjustment already exists for this date and period."
                )

            cursor.execute(
                """
                UPDATE class_adjustment_requests
                SET status = 'FACULTY_ACCEPTED',
                    token_used_at = %s,
                    faculty_responded_at = %s,
                    updated_at = %s
                WHERE id = %s
                RETURNING *;
                """,
                (current_dt, current_dt, current_dt, req_row["id"]),
            )
            updated = dict(cursor.fetchone())

        db_conn.commit()
        updated["requester_name"] = req_row["requester_name"]
        updated["target_name"] = req_row["target_name"]
        return updated

    except psycopg2.IntegrityError as exc:
        db_conn.rollback()
        raise SlotConflictError(
            "Concurrent conflict: another request for this date and period was accepted first."
        ) from exc


def get_request_by_approval_token(token: str, db_conn, now=None) -> dict:
    """Look up an adjustment request by its shareable approval token."""
    clean_token = (token or "").strip()
    if not clean_token:
        raise TokenNotFoundError("Approval link was not found.")

    expire_stale_requests(db_conn, now=get_local_now(now))

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name
            FROM class_adjustment_requests r
            JOIN faculty req_f ON req_f.id = r.requester_faculty_id
            JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
            WHERE r.approval_token = %s;
            """,
            (clean_token,),
        )
        row = cursor.fetchone()

    if not row:
        raise TokenNotFoundError("Approval link is invalid or does not exist.")

    return dict(row)


def record_approval_link_decision(
    token: str,
    decision: str,
    db_conn,
    message: str = "",
    responded_by: str = "",
    now=None,
) -> dict:
    """
    Record Faculty-2's single Accept or Reject decision made through the approval link.
    Any second submission raises TokenAlreadyUsedError and changes nothing.
    """
    clean_token = (token or "").strip()
    if not clean_token:
        raise TokenNotFoundError("Approval link was not found.")

    norm_decision = (decision or "").strip().lower()
    if norm_decision not in ("accept", "reject"):
        raise ValidationError("Please choose either Accept or Reject.")

    current_dt = get_local_now(now)

    try:
        with db_conn.cursor() as cursor:
            # Row lock: two simultaneous submissions are processed one after the other
            cursor.execute(
                """
                SELECT r.*,
                       req_f.name AS requester_name,
                       tgt_f.name AS target_name
                FROM class_adjustment_requests r
                JOIN faculty req_f ON req_f.id = r.requester_faculty_id
                JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
                WHERE r.approval_token = %s
                FOR UPDATE OF r;
                """,
                (clean_token,),
            )
            req_row = cursor.fetchone()
            if not req_row:
                db_conn.rollback()
                raise TokenNotFoundError("Approval link is invalid or does not exist.")

            existing = dict(req_row)

            if existing["token_used_at"] is not None or existing["status"] != "PENDING_FACULTY":
                db_conn.rollback()
                raise TokenAlreadyUsedError(
                    f"This request has already been resolved (status: {existing['status']}).",
                    request_record=existing,
                )

            _, class_end_dt = get_period_window(existing["adjustment_date"], int(existing["period"]))
            if current_dt >= existing["token_expires_at"] or current_dt >= class_end_dt:
                cursor.execute(
                    """
                    UPDATE class_adjustment_requests
                    SET status = 'EXPIRED', updated_at = %s
                    WHERE id = %s;
                    """,
                    (current_dt, existing["id"]),
                )
                db_conn.commit()
                raise TokenExpiredError("This approval link has expired.")

            if norm_decision == "accept":
                slot = (
                    existing["adjustment_date"],
                    existing["period"],
                    existing["target_faculty_id"],
                    existing["requester_faculty_id"],
                )
                cursor.execute(
                    """
                    SELECT id FROM class_adjustment_requests
                    WHERE adjustment_date = %s
                      AND period = %s
                      AND status IN ('FACULTY_ACCEPTED', 'APPROVED')
                      AND (target_faculty_id = %s OR requester_faculty_id = %s)
                    FOR UPDATE;
                    """,
                    slot,
                )
                conflict = cursor.fetchone()
                if not conflict:
                    cursor.execute(
                        """
                        SELECT id FROM timetable_adjustments
                        WHERE adjustment_date = %s
                          AND period = %s
                          AND (faculty_id = %s OR original_faculty_id = %s)
                        FOR UPDATE;
                        """,
                        slot,
                    )
                    conflict = cursor.fetchone()
                if conflict:
                    db_conn.rollback()
                    raise SlotConflictError(
                        "Cannot accept: another class adjustment already occupies this date and period."
                    )

            new_status = "FACULTY_ACCEPTED" if norm_decision == "accept" else "FACULTY_REJECTED"
            responder = (
                (responded_by or "").strip()
                or f"{existing['target_name']} ({existing['target_faculty_id']})"
            )
            cursor.execute(
                """
                UPDATE class_adjustment_requests
                SET status = %s,
                    faculty_response_message = %s,
                    responded_by = %s,
                    token_used_at = %s,
                    faculty_responded_at = %s,
                    updated_at = %s
                WHERE id = %s
                RETURNING *;
                """,
                (
                    new_status,
                    (message or "").strip(),
                    responder,
                    current_dt,
                    current_dt,
                    current_dt,
                    existing["id"],
                ),
            )
            updated = dict(cursor.fetchone())

        db_conn.commit()
        updated["requester_name"] = existing["requester_name"]
        updated["target_name"] = existing["target_name"]
        return updated

    except psycopg2.IntegrityError as exc:
        db_conn.rollback()
        raise SlotConflictError(
            "Concurrent conflict: another request for this date and period was accepted first."
        ) from exc


def coordinator_review_request(
    request_uuid: str,
    decision: str,
    coordinator_username: str,
    db_conn,
    note: str = "",
    now=None,
) -> dict:
    """
    Coordinator final approval/rejection for a Faculty-2-accepted request.
    Approval inserts into timetable_adjustments with expires_at = class_end_dt.
    """
    if decision not in ("approve", "reject"):
        raise ValidationError("Invalid coordinator decision.")

    current_dt = get_local_now(now)
    expire_stale_requests(db_conn, now=current_dt)

    try:
        with db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT r.*,
                       req_f.name AS requester_name,
                       tgt_f.name AS target_name
                FROM class_adjustment_requests r
                JOIN faculty req_f ON req_f.id = r.requester_faculty_id
                JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
                WHERE r.request_uuid = %s
                FOR UPDATE OF r;
                """,
                (request_uuid,),
            )
            req_row = cursor.fetchone()
            if not req_row:
                db_conn.rollback()
                raise ValidationError("Adjustment request not found.")

            if req_row["status"] != "FACULTY_ACCEPTED":
                db_conn.rollback()
                raise ValidationError(
                    f"Only requests accepted by Faculty-2 can be reviewed (current status: {req_row['status']})."
                )

            _, class_end_dt = get_period_window(req_row["adjustment_date"], int(req_row["period"]))
            if class_end_dt <= current_dt:
                cursor.execute(
                    """
                    UPDATE class_adjustment_requests
                    SET status = 'EXPIRED', updated_at = %s
                    WHERE id = %s;
                    """,
                    (current_dt, req_row["id"]),
                )
                db_conn.commit()
                raise TokenExpiredError("Cannot approve: the scheduled class window has already passed.")

            if decision == "reject":
                cursor.execute(
                    """
                    UPDATE class_adjustment_requests
                    SET status = 'COORDINATOR_REJECTED',
                        coordinator_reviewed_by = %s,
                        coordinator_reviewed_at = %s,
                        coordinator_note = %s,
                        updated_at = %s
                    WHERE id = %s
                    RETURNING *;
                    """,
                    (coordinator_username, current_dt, (note or "").strip(), current_dt, req_row["id"]),
                )
                updated = dict(cursor.fetchone())
                db_conn.commit()
                updated["requester_name"] = req_row["requester_name"]
                updated["target_name"] = req_row["target_name"]
                return updated

            # Approve -> insert temporary adjustment record (enforced by UNIQUE constraint)
            cursor.execute(
                """
                INSERT INTO timetable_adjustments (
                    request_id,
                    faculty_id,
                    original_faculty_id,
                    adjustment_date,
                    day_of_week,
                    period,
                    subject_details,
                    expires_at,
                    created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    req_row["id"],
                    req_row["target_faculty_id"],
                    req_row["requester_faculty_id"],
                    req_row["adjustment_date"],
                    req_row["day_of_week"],
                    req_row["period"],
                    req_row["subject_details"],
                    class_end_dt,
                    current_dt,
                ),
            )

            cursor.execute(
                """
                UPDATE class_adjustment_requests
                SET status = 'APPROVED',
                    coordinator_reviewed_by = %s,
                    coordinator_reviewed_at = %s,
                    coordinator_note = %s,
                    updated_at = %s
                WHERE id = %s
                RETURNING *;
                """,
                (coordinator_username, current_dt, (note or "").strip(), current_dt, req_row["id"]),
            )
            updated = dict(cursor.fetchone())

        db_conn.commit()
        updated["requester_name"] = req_row["requester_name"]
        updated["target_name"] = req_row["target_name"]
        return updated

    except psycopg2.IntegrityError as exc:
        db_conn.rollback()
        raise SlotConflictError(
            "Conflict detected: a temporary adjustment already exists for this faculty member on that date and period."
        ) from exc


def get_active_adjustments_for_faculty(faculty_id: str, db_conn, now=None) -> dict:
    """
    Return active (non-expired) temporary adjustments involving `faculty_id`:
    - `taken_over`: classes where `faculty_id` (Faculty-2) is covering for Faculty-1
    - `handed_over`: classes where `faculty_id` (Faculty-1) handed over to Faculty-2
    """
    current_dt = get_local_now(now)
    cleanup_expired_adjustments(db_conn, now=current_dt)

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT a.*,
                   orig_f.name AS original_faculty_name,
                   sub_f.name AS faculty_name
            FROM timetable_adjustments a
            JOIN faculty orig_f ON orig_f.id = a.original_faculty_id
            JOIN faculty sub_f ON sub_f.id = a.faculty_id
            WHERE a.expires_at > %s
              AND (a.faculty_id = %s OR a.original_faculty_id = %s)
            ORDER BY a.adjustment_date ASC, a.period ASC;
            """,
            (current_dt, faculty_id, faculty_id),
        )
        rows = cursor.fetchall()

    taken_over = []
    handed_over = []
    for row in rows:
        item = dict(row)
        if item["faculty_id"] == faculty_id:
            taken_over.append(item)
        if item["original_faculty_id"] == faculty_id:
            handed_over.append(item)

    return {"taken_over": taken_over, "handed_over": handed_over}


def revoke_adjustment_request(
    request_uuid: str,
    requester_faculty_id: str,
    db_conn,
    bypass_emp_check: bool = False,
    now=None,
) -> dict:
    """
    Allow Requesting Faculty (Faculty-1) to revoke a pending, accepted, or active approved
    adjustment request before the class ends. Invalidates email tokens and reverts any
    active timetable_adjustments entry.
    """
    current_dt = get_local_now(now)
    expire_stale_requests(db_conn, now=current_dt)

    req_uuid = (request_uuid or "").strip()
    entered_emp_id = (requester_faculty_id or "").strip()

    if not bypass_emp_check and not entered_emp_id:
        raise ValidationError("Please enter Faculty-1 Emp ID to confirm revocation.")

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name
            FROM class_adjustment_requests r
            JOIN faculty req_f ON req_f.id = r.requester_faculty_id
            JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
            WHERE r.request_uuid = %s
            FOR UPDATE OF r;
            """,
            (req_uuid,),
        )
        req_row = cursor.fetchone()

        if not req_row:
            db_conn.rollback()
            raise ValidationError("Adjustment request was not found.")

        if (
            not bypass_emp_check
            and req_row["requester_faculty_id"].strip().lower() != entered_emp_id.lower()
        ):
            db_conn.rollback()
            raise ValidationError(
                "Entered Emp ID does not match the Requesting Faculty (Faculty-1) for this request."
            )

        if req_row["status"] not in ("PENDING_FACULTY", "FACULTY_ACCEPTED", "APPROVED"):
            db_conn.rollback()
            raise ValidationError(
                f"Cannot revoke this request because its status is already {req_row['status']}."
            )

        if req_row["status"] == "APPROVED":
            _, class_end_dt = get_period_window(
                req_row["adjustment_date"], int(req_row["period"])
            )
            if class_end_dt <= current_dt:
                db_conn.rollback()
                raise ValidationError(
                    "Cannot revoke: the scheduled class window has already ended."
                )

            cursor.execute(
                """
                DELETE FROM timetable_adjustments
                WHERE request_id = %s;
                """,
                (req_row["id"],),
            )

        cursor.execute(
            """
            UPDATE class_adjustment_requests
            SET status = 'REVOKED',
                token_used_at = COALESCE(token_used_at, %s),
                updated_at = %s
            WHERE id = %s
            RETURNING *;
            """,
            (current_dt, current_dt, req_row["id"]),
        )
        updated = dict(cursor.fetchone())

    db_conn.commit()
    updated["requester_name"] = req_row["requester_name"]
    updated["target_name"] = req_row["target_name"]
    return updated