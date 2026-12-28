from collections import Counter
from datetime import date, datetime, time
import logging
from pathlib import Path
import re
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".pdf"}
VALID_PERIODS = set(range(1, 9))

DEFAULT_PERIOD_TIMINGS: dict[int, str] = {
    1: "09:30 - 10:20",
    2: "10:20 - 11:10",
    3: "11:20 - 12:10",
    4: "12:10 - 01:00",
    5: "01:10 - 02:00",
    6: "02:00 - 02:50",
    7: "03:00 - 03:50",
    8: "03:50 - 04:40",
}

DEFAULT_PERIOD_START_TIMES: dict[int, time] = {
    1: time(9, 30),
    2: time(10, 20),
    3: time(11, 20),
    4: time(12, 10),
    5: time(13, 10),
    6: time(14, 0),
    7: time(15, 0),
    8: time(15, 50),
}

DEFAULT_PERIOD_END_TIMES: dict[int, time] = {
    1: time(10, 20),
    2: time(11, 10),
    3: time(12, 10),
    4: time(13, 0),
    5: time(14, 0),
    6: time(14, 50),
    7: time(15, 50),
    8: time(16, 40),
}

_UNCERTAIN_PATTERNS = (
    re.compile(r"\?"),
    re.compile(r"\b(unclear|illegible|unreadable|unknown|n/?a|unsure|blurry)\b", re.IGNORECASE),
    re.compile(r"\[.*?(unclear|illegible|unknown|missing).*?\]", re.IGNORECASE),
)

_EMP_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
_STAFF_MEMBER_RE = re.compile(r"^\s*([A-Za-z0-9]+)\s*[-\u2013\u2014]\s*(.+?)\s*$")
_TIME_RANGE_START_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})")
_TIME_RANGE_END_RE = re.compile(r"-\s*(\d{1,2}):(\d{2})")


class LeaveAdjustmentValidationError(ValueError):
    """Raised when leave form upload or extracted data fails validation."""

    def __init__(self, message: str, errors: Optional[list[str]] = None):
        super().__init__(message)
        self.errors = errors if errors is not None else [message]


def now_ist() -> datetime:
    """Return the current timezone-aware datetime in Asia/Kolkata (IST)."""
    return datetime.now(IST)


def get_period_start_time(
    period: int,
    period_timings: Optional[dict[int, str]] = None,
) -> time:
    """
    Resolve the 24-hour start time for a period (1..8).
    Parses strings like '02:00 - 02:50' (converting afternoon 1..7 PM hours to 13..19)
    with fallback to DEFAULT_PERIOD_START_TIMES.
    """
    if period_timings and period in period_timings:
        match = _TIME_RANGE_START_RE.search(str(period_timings[period]))
        if match:
            hour = int(match.group(1))
            minute = int(match.group(2))
            if 1 <= hour <= 7:
                hour += 12
            return time(hour, minute)
    return DEFAULT_PERIOD_START_TIMES.get(int(period), time(9, 30))


def get_period_end_time(
    period: int,
    period_timings: Optional[dict[int, str]] = None,
) -> time:
    """
    Resolve the 24-hour end time for a period (1..8).
    Parses strings like '02:00 - 02:50' (converting afternoon 1..7 PM hours to 13..19)
    with fallback to DEFAULT_PERIOD_END_TIMES.
    """
    if period_timings and period in period_timings:
        match = _TIME_RANGE_END_RE.search(str(period_timings[period]))
        if match:
            hour = int(match.group(1))
            minute = int(match.group(2))
            if 1 <= hour <= 7:
                hour += 12
            return time(hour, minute)
    return DEFAULT_PERIOD_END_TIMES.get(int(period), time(17, 0))


def is_before_period_start(
    leave_dt: date,
    period: int,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> bool:
    """
    Return True strictly before the scheduled class period starts in IST:
    - Future date (leave_dt > today): True
    - Past date (leave_dt < today): False
    - Today (leave_dt == today): True only while current IST time < period start time.
    """
    current = reference_dt or now_ist()
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    else:
        current = current.astimezone(IST)

    if isinstance(leave_dt, datetime):
        leave_dt = leave_dt.date()

    today = current.date()
    if leave_dt > today:
        return True
    if leave_dt < today:
        return False

    start_t = get_period_start_time(int(period), period_timings=period_timings)
    return current.time() < start_t


def is_adjustment_active(
    leave_dt: date,
    period: int,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> bool:
    """
    Return True while the temporary adjustment has not yet ended:
    - Future date (leave_dt > today): True
    - Past date (leave_dt < today): False
    - Today (leave_dt == today): True until that period's end time in IST passes.
    """
    current = reference_dt or now_ist()
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    else:
        current = current.astimezone(IST)

    if isinstance(leave_dt, datetime):
        leave_dt = leave_dt.date()

    today = current.date()
    if leave_dt > today:
        return True
    if leave_dt < today:
        return False

    end_t = get_period_end_time(int(period), period_timings=period_timings)
    return current.time() < end_t


def prune_expired_adjustments(
    db_conn,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> int:
    """
    Remove expired adjustments whose leave_date < today or (leave_date == today and
    current IST time >= period end time) so substitute faculty immediately revert
    to their actual timetable once the adjusted period finishes.
    """
    current = reference_dt or now_ist()
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    else:
        current = current.astimezone(IST)

    today = current.date()
    ended_periods_today = [
        p
        for p in sorted(VALID_PERIODS)
        if current.time() >= get_period_end_time(p, period_timings=period_timings)
    ]

    deleted = 0
    with db_conn.cursor() as cursor:
        if ended_periods_today:
            placeholders = ", ".join(["%s"] * len(ended_periods_today))
            cursor.execute(
                f"""
                DELETE FROM leave_class_adjustments
                WHERE leave_date < %s
                   OR (leave_date = %s AND period IN ({placeholders}));
                """,
                (today, today, *ended_periods_today),
            )
        else:
            cursor.execute(
                """
                DELETE FROM leave_class_adjustments
                WHERE leave_date < %s;
                """,
                (today,),
            )
        deleted = getattr(cursor, "rowcount", 0) or 0
    db_conn.commit()
    return deleted


def ensure_leave_adjustments_schema(db_conn) -> None:
    """Create the temporary leave_class_adjustments table and indexes if absent."""
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS leave_class_adjustments (
                id SERIAL PRIMARY KEY,
                applicant_faculty_id TEXT NOT NULL,
                applicant_name TEXT NOT NULL,
                leave_date DATE NOT NULL,
                period INTEGER NOT NULL CHECK (period BETWEEN 1 AND 8),
                substitute_faculty_id TEXT NOT NULL,
                substitute_name TEXT NOT NULL,
                source_filename TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_leave_adj_applicant_date_period_sub
                    UNIQUE (applicant_faculty_id, leave_date, period, substitute_faculty_id)
            );
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_leave_adj_date_period_sub
                ON leave_class_adjustments (leave_date, period, substitute_faculty_id);
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_leave_adj_date_period_app
                ON leave_class_adjustments (leave_date, period, applicant_faculty_id);
            """
        )
    db_conn.commit()


def list_faculty_choices(db_conn) -> list[dict]:
    """Fetch faculty records from database for Applicant / Substitute dropdowns."""
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, name
            FROM faculty
            ORDER BY name ASC, id ASC;
            """
        )
        return [
            {"id": str(row["id"]).strip(), "name": str(row["name"]).strip()}
            for row in cursor.fetchall()
        ]


def get_leave_adjustment_by_id(db_conn, adjustment_id: int) -> Optional[dict]:
    """Fetch a single leave_class_adjustments record by primary key ID."""
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                id,
                applicant_faculty_id,
                applicant_name,
                leave_date,
                period,
                substitute_faculty_id,
                substitute_name,
                source_filename
            FROM leave_class_adjustments
            WHERE id = %s
            LIMIT 1;
            """,
            (adjustment_id,),
        )
        row = cursor.fetchone()
    return dict(row) if row else None


def _resolve_faculty_name(db_conn, faculty_id: str) -> str:
    clean_id = parse_employee_id(faculty_id, field_label="Faculty ID")
    with db_conn.cursor() as cursor:
        cursor.execute(
            "SELECT id, name FROM faculty WHERE CAST(id AS TEXT) = %s LIMIT 1;",
            (clean_id,),
        )
        row = cursor.fetchone()
    if not row:
        raise LeaveAdjustmentValidationError(
            f"Selected faculty ID '{clean_id}' was not found in the database."
        )
    return " ".join(str(row["name"]).split())


def validate_upload_filename(filename: str) -> str:
    """Validate that an uploaded leave form has an allowed extension."""
    if not filename or not str(filename).strip():
        raise LeaveAdjustmentValidationError("No leave form file was provided.")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise LeaveAdjustmentValidationError(
            f"Unsupported file format '{ext or 'none'}'. Allowed formats: {allowed}."
        )
    return ext


def _has_uncertainty_marker(value: str) -> bool:
    text = str(value or "").strip()
    return any(pattern.search(text) for pattern in _UNCERTAIN_PATTERNS)


def parse_period_expression(raw_period: str) -> list[int]:
    """Expand a raw period expression like '1, 2', '6,7', or '1-3' into unique integer periods."""
    if raw_period is None or not str(raw_period).strip():
        return []
    text = str(raw_period).strip()
    if _has_uncertainty_marker(text):
        raise LeaveAdjustmentValidationError(
            f"Uncertain OCR text in raw_period: '{text}'."
        )

    expanded: list[int] = []
    tokens = re.split(r"[,&/\s]+", text)
    for token in tokens:
        if not token:
            continue
        if "-" in token:
            parts = token.split("-")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                start, end = int(parts[0]), int(parts[1])
                if start > end:
                    raise LeaveAdjustmentValidationError(
                        f"Invalid period range '{token}' in raw_period '{text}'."
                    )
                expanded.extend(range(start, end + 1))
            else:
                raise LeaveAdjustmentValidationError(
                    f"Unparseable period token '{token}' in raw_period '{text}'."
                )
        elif token.isdigit():
            expanded.append(int(token))
        else:
            raise LeaveAdjustmentValidationError(
                f"Unparseable period token '{token}' in raw_period '{text}'."
            )

    return list(dict.fromkeys(expanded))


def parse_employee_id(raw_id: Any, field_label: str = "Employee ID") -> str:
    """Validate and normalize an employee ID."""
    if raw_id is None:
        raise LeaveAdjustmentValidationError(f"Missing {field_label}.")
    text = str(raw_id).strip()
    if not text:
        raise LeaveAdjustmentValidationError(f"Missing {field_label}.")
    if _has_uncertainty_marker(text):
        raise LeaveAdjustmentValidationError(
            f"Low-confidence/uncertain {field_label}: '{text}'."
        )
    if not _EMP_ID_RE.match(text):
        raise LeaveAdjustmentValidationError(
            f"Unparseable {field_label}: '{text}'. Expected an alphanumeric ID."
        )
    return text


def parse_staff_member(raw_staff: Any) -> tuple[str, str]:
    """
    Parse '<Employee ID> - <Name>' (e.g. '361 - RVS Lalitha') into
    (employee_id, display_name). Raises LeaveAdjustmentValidationError if unparseable.
    """
    if raw_staff is None or not str(raw_staff).strip():
        raise LeaveAdjustmentValidationError("Missing substitute staff member value.")
    text = str(raw_staff).strip()
    if _has_uncertainty_marker(text):
        raise LeaveAdjustmentValidationError(
            f"Low-confidence/uncertain substitute staff member: '{text}'."
        )

    match = _STAFF_MEMBER_RE.match(text)
    if not match:
        raise LeaveAdjustmentValidationError(
            f"Unparseable substitute staff member '{text}'. "
            "Expected format '<Employee ID> - <Name>' (e.g. '361 - RVS Lalitha')."
        )

    emp_id = parse_employee_id(match.group(1), field_label="substitute Employee ID")
    display_name = " ".join(match.group(2).split())
    if not display_name or _has_uncertainty_marker(display_name):
        raise LeaveAdjustmentValidationError(
            f"Missing or uncertain substitute display name in '{text}'."
        )
    return emp_id, display_name


def parse_leave_date(raw_date: Any) -> date:
    """Parse a date object or common date string (YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY)."""
    if isinstance(raw_date, datetime):
        return raw_date.date()
    if isinstance(raw_date, date):
        return raw_date
    if raw_date is None or not str(raw_date).strip():
        raise LeaveAdjustmentValidationError(
            "Leave date is missing. Extract a valid date from the form or pass leave_date explicitly."
        )

    text = str(raw_date).strip()
    if _has_uncertainty_marker(text):
        raise LeaveAdjustmentValidationError(
            f"Low-confidence/uncertain leave date: '{text}'."
        )

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    raise LeaveAdjustmentValidationError(
        f"Invalid leave date '{text}'. Expected YYYY-MM-DD (or DD/MM/YYYY)."
    )


def _extract_date_from_payload(extraction_result: dict) -> Optional[str]:
    for key in ("Leave Date", "leave_date", "Date", "date"):
        val = extraction_result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()

    applicant = extraction_result.get("Faculty 1 (Applicant)") or {}
    if isinstance(applicant, dict):
        for key in ("Leave Date", "leave_date", "Date", "date"):
            val = applicant.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    return None


def _normalize_staff_key(raw_text: str) -> str:
    return " ".join(str(raw_text or "").strip().split())


def validate_and_normalize_extraction(
    extraction_result: dict,
    leave_date: Any = None,
) -> dict:
    if not isinstance(extraction_result, dict):
        raise LeaveAdjustmentValidationError("Extraction output must be a JSON object.")

    errors: list[str] = []

    confidence = str(extraction_result.get("confidence", "") or "").strip().lower()
    uncertain_fields = extraction_result.get("uncertain_fields") or []
    if confidence == "low":
        errors.append("OCR extraction flagged as low confidence; manual review required.")
    if isinstance(uncertain_fields, list) and uncertain_fields:
        errors.append(
            "OCR extraction reported uncertain fields: "
            + ", ".join(str(f) for f in uncertain_fields)
            + "."
        )

    applicant = extraction_result.get("Faculty 1 (Applicant)")
    applicant_id = ""
    applicant_name = ""
    if not isinstance(applicant, dict):
        errors.append("Missing 'Faculty 1 (Applicant)' section in extraction output.")
    else:
        try:
            applicant_id = parse_employee_id(
                applicant.get("Employee ID"), field_label="applicant Employee ID"
            )
        except LeaveAdjustmentValidationError as exc:
            errors.append(str(exc))

        raw_app_name = str(applicant.get("Name of the Staff Member") or "").strip()
        if not raw_app_name:
            errors.append("Missing applicant 'Name of the Staff Member'.")
        elif _has_uncertainty_marker(raw_app_name):
            errors.append(f"Low-confidence/uncertain applicant name: '{raw_app_name}'.")
        else:
            applicant_name = " ".join(raw_app_name.split())

    extracted_date = _extract_date_from_payload(extraction_result)
    resolved_date: Optional[date] = None
    try:
        resolved_date = parse_leave_date(extracted_date if extracted_date is not None else leave_date)
    except LeaveAdjustmentValidationError as exc:
        errors.append(str(exc))

    expanded_raw = extraction_result.get("Expanded Period Adjustments")
    grid_rows_raw = extraction_result.get("Table Grid Rows")

    if not isinstance(expanded_raw, list) or len(expanded_raw) == 0:
        errors.append("No records found in 'Expanded Period Adjustments'.")
        expanded_raw = []

    if not isinstance(grid_rows_raw, list):
        errors.append("Missing 'Table Grid Rows' reference data for validation.")
        grid_rows_raw = []

    normalized_adjustments: list[dict] = []
    expanded_counter: Counter = Counter()

    for idx, entry in enumerate(expanded_raw, start=1):
        if not isinstance(entry, dict):
            errors.append(f"Expanded adjustment #{idx} is not a valid object.")
            continue

        raw_p = entry.get("Period")
        period_num: Optional[int] = None
        try:
            if isinstance(raw_p, bool) or raw_p is None:
                raise ValueError("not an int")
            period_num = int(raw_p)
            if period_num not in VALID_PERIODS:
                errors.append(
                    f"Expanded adjustment #{idx} has out-of-range period '{raw_p}' (expected 1-8)."
                )
                period_num = None
        except (TypeError, ValueError):
            errors.append(f"Expanded adjustment #{idx} has invalid period '{raw_p}'.")

        raw_staff = entry.get("Name of the Staff Member")
        sub_id = ""
        sub_name = ""
        try:
            sub_id, sub_name = parse_staff_member(raw_staff)
        except LeaveAdjustmentValidationError as exc:
            errors.append(f"Expanded adjustment #{idx}: {exc}")

        if period_num is not None and raw_staff is not None:
            expanded_counter[(period_num, _normalize_staff_key(str(raw_staff)))] += 1

        if period_num is not None and sub_id and sub_name:
            normalized_adjustments.append(
                {
                    "period": period_num,
                    "substitute_faculty_id": sub_id,
                    "substitute_name": sub_name,
                    "raw_staff_member": _normalize_staff_key(str(raw_staff)),
                }
            )

    derived_counter: Counter = Counter()
    grid_parse_ok = True

    for row_idx, row in enumerate(grid_rows_raw, start=1):
        if not isinstance(row, dict):
            msg = f"Table Grid Row #{row_idx} is not a valid object."
            logger.warning("Leave form grid validation mismatch: %s", msg)
            errors.append(msg)
            grid_parse_ok = False
            continue

        raw_period_str = row.get("raw_period")
        row_periods_field = row.get("periods")
        row_staff = _normalize_staff_key(str(row.get("Name of the Staff Member") or ""))

        try:
            derived_periods = parse_period_expression(raw_period_str)
        except LeaveAdjustmentValidationError as exc:
            logger.warning("Leave form grid row #%d parse error: %s", row_idx, exc)
            errors.append(f"Table Grid Row #{row_idx}: {exc}")
            grid_parse_ok = False
            continue

        if row_periods_field is not None:
            try:
                listed_periods = [int(p) for p in row_periods_field]
            except (TypeError, ValueError):
                listed_periods = []
            if derived_periods and listed_periods != derived_periods:
                msg = (
                    f"Table Grid Row #{row_idx} mismatch: raw_period '{raw_period_str}' "
                    f"expands to {derived_periods}, but 'periods' contains {listed_periods}."
                )
                logger.warning("Leave form grid validation mismatch: %s", msg)
                errors.append(msg)

        for p in derived_periods:
            derived_counter[(p, row_staff)] += 1

    if grid_parse_ok and expanded_raw and derived_counter != expanded_counter:
        missing_in_expanded = derived_counter - expanded_counter
        extra_in_expanded = expanded_counter - derived_counter
        parts = []
        if missing_in_expanded:
            missing_desc = ", ".join(
                f"(Period {p}, '{staff}') x{cnt}"
                for (p, staff), cnt in sorted(missing_in_expanded.items())
            )
            parts.append(
                f"present in Table Grid Rows but missing in Expanded Period Adjustments: {missing_desc}"
            )
        if extra_in_expanded:
            extra_desc = ", ".join(
                f"(Period {p}, '{staff}') x{cnt}"
                for (p, staff), cnt in sorted(extra_in_expanded.items())
            )
            parts.append(
                f"present in Expanded Period Adjustments but not derivable from Table Grid Rows: {extra_desc}"
            )
        mismatch_msg = (
            "Validation mismatch between Table Grid Rows and Expanded Period Adjustments: "
            + "; ".join(parts)
        )
        logger.warning("%s", mismatch_msg)
        errors.append(mismatch_msg)

    if errors:
        logger.warning(
            "Leave form validation failed (%d error(s)): %s",
            len(errors),
            " | ".join(errors),
        )
        raise LeaveAdjustmentValidationError("; ".join(errors), errors=errors)

    return {
        "applicant_faculty_id": applicant_id,
        "applicant_name": applicant_name,
        "leave_date": resolved_date,
        "adjustments": normalized_adjustments,
    }


def save_leave_adjustments(
    normalized: dict,
    db_conn,
    source_filename: str = "",
) -> list[dict]:
    applicant_id = normalized["applicant_faculty_id"]
    applicant_name = normalized["applicant_name"]
    leave_date = normalized["leave_date"]
    adjustments = normalized["adjustments"]

    affected_periods = sorted({item["period"] for item in adjustments})

    try:
        with db_conn.cursor() as cursor:
            if affected_periods:
                placeholders = ", ".join(["%s"] * len(affected_periods))
                cursor.execute(
                    f"""
                    DELETE FROM leave_class_adjustments
                    WHERE applicant_faculty_id = %s
                      AND leave_date = %s
                      AND period IN ({placeholders});
                    """,
                    (applicant_id, leave_date, *affected_periods),
                )

            for item in adjustments:
                cursor.execute(
                    """
                    INSERT INTO leave_class_adjustments (
                        applicant_faculty_id,
                        applicant_name,
                        leave_date,
                        period,
                        substitute_faculty_id,
                        substitute_name,
                        source_filename
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (applicant_faculty_id, leave_date, period, substitute_faculty_id)
                    DO UPDATE SET
                        applicant_name = EXCLUDED.applicant_name,
                        substitute_name = EXCLUDED.substitute_name,
                        source_filename = EXCLUDED.source_filename,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        applicant_id,
                        applicant_name,
                        leave_date,
                        item["period"],
                        item["substitute_faculty_id"],
                        item["substitute_name"],
                        source_filename or "",
                    ),
                )

            placeholders = ", ".join(["%s"] * len(affected_periods))
            cursor.execute(
                f"""
                SELECT
                    id,
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                FROM leave_class_adjustments
                WHERE applicant_faculty_id = %s
                  AND leave_date = %s
                  AND period IN ({placeholders})
                ORDER BY period ASC, substitute_faculty_id ASC;
                """,
                (applicant_id, leave_date, *affected_periods),
            )
            saved_rows = [dict(r) for r in cursor.fetchall()]

        db_conn.commit()
        return saved_rows
    except Exception:
        db_conn.rollback()
        raise


def upsert_manual_adjustment(
    db_conn,
    leave_date: Any,
    period: Any,
    applicant_faculty_id: str,
    substitute_faculty_id: str,
    source_filename: str = "Manual Entry",
) -> dict:
    """Create or update a single temporary class adjustment from manual form input."""
    eff_date = parse_leave_date(leave_date)
    try:
        period_num = int(period)
    except (TypeError, ValueError):
        raise LeaveAdjustmentValidationError(f"Invalid period '{period}'.")
    if period_num not in VALID_PERIODS:
        raise LeaveAdjustmentValidationError(f"Period '{period_num}' must be between 1 and 8.")

    app_id = parse_employee_id(applicant_faculty_id, field_label="Applicant Faculty")
    sub_id = parse_employee_id(substitute_faculty_id, field_label="Substitute Faculty")
    if app_id == sub_id:
        raise LeaveAdjustmentValidationError(
            "Applicant (On Leave) and Substitute Faculty cannot be the same person."
        )

    app_name = _resolve_faculty_name(db_conn, app_id)
    sub_name = _resolve_faculty_name(db_conn, sub_id)

    try:
        with db_conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO leave_class_adjustments (
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (applicant_faculty_id, leave_date, period, substitute_faculty_id)
                DO UPDATE SET
                    applicant_name = EXCLUDED.applicant_name,
                    substitute_name = EXCLUDED.substitute_name,
                    source_filename = EXCLUDED.source_filename,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (app_id, app_name, eff_date, period_num, sub_id, sub_name, source_filename),
            )
            cursor.execute(
                """
                SELECT
                    id,
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                FROM leave_class_adjustments
                WHERE applicant_faculty_id = %s
                  AND leave_date = %s
                  AND period = %s
                  AND substitute_faculty_id = %s
                LIMIT 1;
                """,
                (app_id, eff_date, period_num, sub_id),
            )
            row = cursor.fetchone()
        db_conn.commit()
        return dict(row) if row else {}
    except Exception:
        db_conn.rollback()
        raise


def update_leave_adjustment(
    db_conn,
    adjustment_id: int,
    leave_date: Any,
    period: Any,
    applicant_faculty_id: str,
    substitute_faculty_id: str,
    period_timings: Optional[dict[int, str]] = None,
) -> dict:
    """
    Update an existing leave_class_adjustments row by primary key ID.
    Allowed only before the scheduled class period starts in IST.
    """
    existing = get_leave_adjustment_by_id(db_conn, adjustment_id)
    if not existing:
        raise LeaveAdjustmentValidationError(f"Adjustment #{adjustment_id} not found.")

    if not is_before_period_start(
        existing["leave_date"],
        existing["period"],
        period_timings=period_timings,
    ):
        raise LeaveAdjustmentValidationError(
            "Editing is locked because the scheduled class period has already started."
        )

    eff_date = parse_leave_date(leave_date)
    try:
        period_num = int(period)
    except (TypeError, ValueError):
        raise LeaveAdjustmentValidationError(f"Invalid period '{period}'.")
    if period_num not in VALID_PERIODS:
        raise LeaveAdjustmentValidationError(f"Period '{period_num}' must be between 1 and 8.")

    if not is_before_period_start(
        eff_date,
        period_num,
        period_timings=period_timings,
    ):
        raise LeaveAdjustmentValidationError(
            "Cannot move an adjustment to a period that has already started."
        )

    app_id = parse_employee_id(applicant_faculty_id, field_label="Applicant Faculty")
    sub_id = parse_employee_id(substitute_faculty_id, field_label="Substitute Faculty")
    if app_id == sub_id:
        raise LeaveAdjustmentValidationError(
            "Applicant (On Leave) and Substitute Faculty cannot be the same person."
        )

    app_name = _resolve_faculty_name(db_conn, app_id)
    sub_name = _resolve_faculty_name(db_conn, sub_id)

    try:
        with db_conn.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM leave_class_adjustments
                WHERE id <> %s
                  AND applicant_faculty_id = %s
                  AND leave_date = %s
                  AND period = %s
                  AND substitute_faculty_id = %s;
                """,
                (adjustment_id, app_id, eff_date, period_num, sub_id),
            )
            cursor.execute(
                """
                UPDATE leave_class_adjustments
                SET
                    leave_date = %s,
                    period = %s,
                    applicant_faculty_id = %s,
                    applicant_name = %s,
                    substitute_faculty_id = %s,
                    substitute_name = %s,
                    source_filename = CASE
                        WHEN COALESCE(source_filename, '') = '' THEN 'Edited Manually'
                        WHEN source_filename LIKE '%%(edited)' THEN source_filename
                        ELSE source_filename || ' (edited)'
                    END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                """,
                (eff_date, period_num, app_id, app_name, sub_id, sub_name, adjustment_id),
            )
            cursor.execute(
                """
                SELECT
                    id,
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                FROM leave_class_adjustments
                WHERE id = %s;
                """,
                (adjustment_id,),
            )
            row = cursor.fetchone()
        db_conn.commit()
        if not row:
            raise LeaveAdjustmentValidationError(f"Adjustment #{adjustment_id} not found.")
        return dict(row)
    except Exception:
        db_conn.rollback()
        raise


def delete_leave_adjustment(
    db_conn,
    adjustment_id: int,
    is_admin: bool = False,
    period_timings: Optional[dict[int, str]] = None,
) -> None:
    """
    Delete a leave_class_adjustments record by primary key ID.
    Allowed ONLY for administrators and ONLY before the scheduled class period starts.
    """
    if not is_admin:
        raise LeaveAdjustmentValidationError(
            "Only administrators are allowed to delete class adjustments."
        )

    existing = get_leave_adjustment_by_id(db_conn, adjustment_id)
    if not existing:
        raise LeaveAdjustmentValidationError(f"Adjustment #{adjustment_id} not found.")

    if not is_before_period_start(
        existing["leave_date"],
        existing["period"],
        period_timings=period_timings,
    ):
        raise LeaveAdjustmentValidationError(
            "Cannot delete this adjustment because the scheduled class period has already started."
        )

    try:
        with db_conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM leave_class_adjustments WHERE id = %s;",
                (adjustment_id,),
            )
        db_conn.commit()
    except Exception:
        db_conn.rollback()
        raise


def process_leave_form_upload(
    file_path: str,
    db_conn,
    leave_date: Any = None,
    extractor: Optional[Callable[[str], dict]] = None,
    source_filename: Optional[str] = None,
) -> dict:
    path = Path(file_path)
    display_name = source_filename or path.name
    validate_upload_filename(display_name)

    if extractor is None:
        from extract_leave_form import parse_leave_form
        extractor = parse_leave_form

    raw_output = extractor(str(path))
    normalized = validate_and_normalize_extraction(raw_output, leave_date=leave_date)
    saved = save_leave_adjustments(normalized, db_conn, source_filename=display_name)

    return {
        "applicant_faculty_id": normalized["applicant_faculty_id"],
        "applicant_name": normalized["applicant_name"],
        "leave_date": normalized["leave_date"].isoformat(),
        "saved_count": len(saved),
        "adjustments": saved,
    }


def list_leave_adjustments(
    db_conn,
    leave_date: Any = None,
    include_expired: bool = False,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> list[dict]:
    """
    List recorded leave adjustments. Filters out expired adjustments whose class period
    end time has passed in IST, and marks each active row with can_edit / can_delete_by_admin
    (True only strictly before the period start time).
    """
    with db_conn.cursor() as cursor:
        if leave_date is not None and str(leave_date).strip():
            eff_date = parse_leave_date(leave_date)
            cursor.execute(
                """
                SELECT
                    id,
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                FROM leave_class_adjustments
                WHERE leave_date = %s
                ORDER BY leave_date DESC, period ASC, substitute_faculty_id ASC;
                """,
                (eff_date,),
            )
        else:
            cursor.execute(
                """
                SELECT
                    id,
                    applicant_faculty_id,
                    applicant_name,
                    leave_date,
                    period,
                    substitute_faculty_id,
                    substitute_name,
                    source_filename
                FROM leave_class_adjustments
                ORDER BY leave_date DESC, period ASC, substitute_faculty_id ASC
                LIMIT 100;
                """
            )
        rows = [dict(r) for r in cursor.fetchall()]

    timings_map = period_timings or DEFAULT_PERIOD_TIMINGS
    enriched: list[dict] = []
    for row in rows:
        active = is_adjustment_active(
            row["leave_date"],
            row["period"],
            reference_dt=reference_dt,
            period_timings=timings_map,
        )
        before_start = is_before_period_start(
            row["leave_date"],
            row["period"],
            reference_dt=reference_dt,
            period_timings=timings_map,
        )
        row["is_active"] = active
        row["can_edit"] = before_start
        row["can_delete_by_admin"] = before_start
        row["period_timing"] = timings_map.get(int(row["period"]), "")
        if include_expired or active:
            enriched.append(row)
    return enriched