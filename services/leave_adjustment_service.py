from collections import Counter
from datetime import date, datetime
import logging
from pathlib import Path
import re
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".pdf"}
VALID_PERIODS = set(range(1, 9))

# Patterns suggesting low-confidence / unreadable OCR output
_UNCERTAIN_PATTERNS = (
    re.compile(r"\?"),
    re.compile(r"\b(unclear|illegible|unreadable|unknown|n/?a|unsure|blurry)\b", re.IGNORECASE),
    re.compile(r"\[.*?(unclear|illegible|unknown|missing).*?\]", re.IGNORECASE),
)

_EMP_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
_STAFF_MEMBER_RE = re.compile(r"^\s*([A-Za-z0-9]+)\s*[-\u2013\u2014]\s*(.+?)\s*$")


class LeaveAdjustmentValidationError(ValueError):
    """Raised when leave form upload or extracted data fails validation."""

    def __init__(self, message: str, errors: Optional[list[str]] = None):
        super().__init__(message)
        self.errors = errors if errors is not None else [message]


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
    """
    Validate extractor output and produce clean persistence-ready records.

    - Uses 'Expanded Period Adjustments' as the source of truth for persistence.
    - Uses 'Table Grid Rows' strictly as a validation reference; any mismatch
      between grid rows and expanded adjustments is logged and surfaced as an error.
    - Preserves multiple distinct substitutes for the same period (e.g., Period 7).
    - Rejects low-confidence OCR flags, missing leave date, or unparseable employee IDs.
    """
    if not isinstance(extraction_result, dict):
        raise LeaveAdjustmentValidationError("Extraction output must be a JSON object.")

    errors: list[str] = []

    # 1. Explicit OCR confidence / uncertainty flags from extractor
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

    # 2. Applicant details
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

    # 3. Leave date (form value takes precedence if present; otherwise parameter is required)
    extracted_date = _extract_date_from_payload(extraction_result)
    resolved_date: Optional[date] = None
    try:
        resolved_date = parse_leave_date(extracted_date if extracted_date is not None else leave_date)
    except LeaveAdjustmentValidationError as exc:
        errors.append(str(exc))

    # 4. Validate Expanded Period Adjustments (source of truth)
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

    # 5. Cross-validate Expanded Period Adjustments against Table Grid Rows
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
    """
    Persist validated temporary class adjustments idempotently.

    - Replaces prior adjustments for the same (applicant_faculty_id, leave_date, period)
      so re-importing the same form never creates duplicate rows.
    - Preserves multiple different substitutes assigned to the same period
      (e.g., Period 7 assigned to both U.P. Kumar and Mounica).
    - Does not alter the permanent `timetable` table.
    """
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


def process_leave_form_upload(
    file_path: str,
    db_conn,
    leave_date: Any = None,
    extractor: Optional[Callable[[str], dict]] = None,
    source_filename: Optional[str] = None,
) -> dict:
    """
    End-to-end pipeline: validate file extension -> run extract_leave_form ->
    validate & cross-check grid vs expanded rows -> persist idempotently.
    """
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


def list_leave_adjustments(db_conn, leave_date: Any = None) -> list[dict]:
    """Return stored temporary leave adjustments, optionally filtered by date."""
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
        return [dict(r) for r in cursor.fetchall()]