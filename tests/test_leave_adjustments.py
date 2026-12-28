from datetime import date
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

try:
    from flask import Flask
except ImportError:  # pragma: no cover
    Flask = None

from services.leave_adjustment_service import (
    LeaveAdjustmentValidationError,
    ensure_leave_adjustments_schema,
    list_leave_adjustments,
    parse_period_expression,
    parse_staff_member,
    process_leave_form_upload,
    save_leave_adjustments,
    validate_and_normalize_extraction,
)


class FakeCursor:
    """In-memory SQL cursor emulating leave_class_adjustments queries for unit tests."""

    def __init__(self, conn: "FakeDBConnection"):
        self.conn = conn
        self._results: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql: str, params=None):
        normalized_sql = " ".join(sql.strip().split())
        params = tuple(params) if params is not None else ()

        if normalized_sql.startswith(("CREATE TABLE", "CREATE INDEX", "SET ", "BEGIN")):
            if normalized_sql.startswith("CREATE TABLE"):
                self.conn.schema_initialized = True
            self._results = []
            return

        if normalized_sql.startswith("DELETE FROM leave_class_adjustments"):
            applicant_id = params[0]
            leave_dt = params[1]
            periods = set(params[2:])
            self.conn.rows = [
                row
                for row in self.conn.rows
                if not (
                    row["applicant_faculty_id"] == applicant_id
                    and row["leave_date"] == leave_dt
                    and row["period"] in periods
                )
            ]
            self._results = []
            return

        if normalized_sql.startswith("INSERT INTO leave_class_adjustments"):
            (
                applicant_id,
                applicant_name,
                leave_dt,
                period,
                sub_id,
                sub_name,
                source_filename,
            ) = params

            for existing in self.conn.rows:
                if (
                    existing["applicant_faculty_id"] == applicant_id
                    and existing["leave_date"] == leave_dt
                    and existing["period"] == period
                    and existing["substitute_faculty_id"] == sub_id
                ):
                    existing["applicant_name"] = applicant_name
                    existing["substitute_name"] = sub_name
                    existing["source_filename"] = source_filename
                    self._results = []
                    return

            self.conn.next_id += 1
            self.conn.rows.append(
                {
                    "id": self.conn.next_id,
                    "applicant_faculty_id": applicant_id,
                    "applicant_name": applicant_name,
                    "leave_date": leave_dt,
                    "period": period,
                    "substitute_faculty_id": sub_id,
                    "substitute_name": sub_name,
                    "source_filename": source_filename,
                }
            )
            self._results = []
            return

        if normalized_sql.startswith("SELECT") and "FROM leave_class_adjustments" in normalized_sql:
            if "WHERE applicant_faculty_id = %s" in normalized_sql:
                applicant_id = params[0]
                leave_dt = params[1]
                periods = set(params[2:])
                matched = [
                    dict(r)
                    for r in self.conn.rows
                    if r["applicant_faculty_id"] == applicant_id
                    and r["leave_date"] == leave_dt
                    and r["period"] in periods
                ]
                matched.sort(key=lambda r: (r["period"], r["substitute_faculty_id"]))
                self._results = matched
            elif "WHERE leave_date = %s" in normalized_sql:
                leave_dt = params[0]
                matched = [dict(r) for r in self.conn.rows if r["leave_date"] == leave_dt]
                matched.sort(key=lambda r: (r["period"], r["substitute_faculty_id"]))
                self._results = matched
            else:
                matched = [dict(r) for r in self.conn.rows]
                matched.sort(
                    key=lambda r: (r["leave_date"], -r["period"], r["substitute_faculty_id"]),
                    reverse=True,
                )
                self._results = matched[:100]
            return

        raise AssertionError(f"Unexpected SQL in FakeCursor: {normalized_sql}")

    def fetchall(self):
        return list(self._results)


class FakeDBConnection:
    """In-memory connection tracking rows, commits, rollbacks, and close calls."""

    def __init__(self):
        self.rows: list[dict] = []
        self.next_id = 0
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.schema_initialized = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _sample_extraction_payload(leave_date_value=None) -> dict:
    payload = {
        "Faculty 1 (Applicant)": {
            "Employee ID": "245",
            "Name of the Staff Member": "Dr. K. Anitha",
        },
        "Table Grid Rows": [
            {"raw_period": "1, 2", "periods": [1, 2], "Name of the Staff Member": "361 - RVS Lalitha"},
            {"raw_period": "7", "periods": [7], "Name of the Staff Member": "310 - U.P. Kumar"},
            {"raw_period": "7", "periods": [7], "Name of the Staff Member": "412 - Mounica"},
        ],
        "Expanded Period Adjustments": [
            {"Period": 1, "Name of the Staff Member": "361 - RVS Lalitha"},
            {"Period": 2, "Name of the Staff Member": "361 - RVS Lalitha"},
            {"Period": 7, "Name of the Staff Member": "310 - U.P. Kumar"},
            {"Period": 7, "Name of the Staff Member": "412 - Mounica"},
        ],
    }
    if leave_date_value is not None:
        payload["Leave Date"] = leave_date_value
    return payload


def _compute_faculty_busy_slots(
    base_timetable: list[dict],
    db_conn: FakeDBConnection,
    query_date: date,
) -> set[tuple[str, int]]:
    """
    Overlay temporary leave adjustments for `query_date` onto a permanent timetable
    without mutating `base_timetable`.
    """
    busy = {
        (row["faculty_id"], row["period"])
        for row in base_timetable
        if row["day_name"] == query_date.strftime("%A")
    }
    for adj in list_leave_adjustments(db_conn, leave_date=query_date):
        busy.add((adj["applicant_faculty_id"], adj["period"]))
        busy.add((adj["substitute_faculty_id"], adj["period"]))
    return busy


class LeaveAdjustmentFeatureTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDBConnection()
        ensure_leave_adjustments_schema(self.db)

    def test_parse_comma_separated_periods(self):
        self.assertEqual(parse_period_expression("1, 2"), [1, 2])
        self.assertEqual(parse_period_expression("6,7"), [6, 7])
        self.assertEqual(parse_period_expression("1-3, 3, 5"), [1, 2, 3, 5])
        with self.assertRaises(LeaveAdjustmentValidationError):
            parse_period_expression("5-2")
        with self.assertRaises(LeaveAdjustmentValidationError):
            parse_period_expression("1, ?")

    def test_parse_staff_member_extracts_clean_id_and_name(self):
        emp_id, name = parse_staff_member("361 - RVS   Lalitha")
        self.assertEqual(emp_id, "361")
        self.assertEqual(name, "RVS Lalitha")

        with self.assertRaises(LeaveAdjustmentValidationError):
            parse_staff_member("RVS Lalitha")
        with self.assertRaises(LeaveAdjustmentValidationError):
            parse_staff_member("361 - ???")

    def test_period_7_double_substitute_stores_both_records(self):
        normalized = validate_and_normalize_extraction(
            _sample_extraction_payload(), leave_date="2026-12-28"
        )
        saved = save_leave_adjustments(normalized, self.db, source_filename="leave_form.pdf")

        period_7_rows = [row for row in saved if row["period"] == 7]
        self.assertEqual(len(period_7_rows), 2)
        self.assertEqual(
            {row["substitute_faculty_id"] for row in period_7_rows},
            {"310", "412"},
        )
        self.assertEqual(
            {row["substitute_name"] for row in period_7_rows},
            {"U.P. Kumar", "Mounica"},
        )

    def test_idempotent_reimport_does_not_duplicate_and_replaces_changes(self):
        first = validate_and_normalize_extraction(
            _sample_extraction_payload(), leave_date="2026-12-28"
        )
        save_leave_adjustments(first, self.db, source_filename="form_v1.pdf")
        save_leave_adjustments(first, self.db, source_filename="form_v1.pdf")
        self.assertEqual(len(self.db.rows), 4)

        updated_payload = {
            "Faculty 1 (Applicant)": {
                "Employee ID": "245",
                "Name of the Staff Member": "Dr. K. Anitha",
            },
            "Table Grid Rows": [
                {"raw_period": "1, 2", "periods": [1, 2], "Name of the Staff Member": "509 - S. Ravi"},
            ],
            "Expanded Period Adjustments": [
                {"Period": 1, "Name of the Staff Member": "509 - S. Ravi"},
                {"Period": 2, "Name of the Staff Member": "509 - S. Ravi"},
            ],
        }
        second = validate_and_normalize_extraction(updated_payload, leave_date="2026-12-28")
        save_leave_adjustments(second, self.db, source_filename="form_v2.pdf")

        self.assertEqual(len(self.db.rows), 4)
        p1_subs = {r["substitute_faculty_id"] for r in self.db.rows if r["period"] == 1}
        self.assertEqual(p1_subs, {"509"})

    def test_grid_vs_expanded_mismatch_is_logged_and_surfaced(self):
        mismatched = {
            "Faculty 1 (Applicant)": {
                "Employee ID": "245",
                "Name of the Staff Member": "Dr. K. Anitha",
            },
            "Table Grid Rows": [
                {"raw_period": "1, 2", "periods": [1, 2], "Name of the Staff Member": "361 - RVS Lalitha"},
            ],
            "Expanded Period Adjustments": [
                {"Period": 1, "Name of the Staff Member": "361 - RVS Lalitha"},
            ],
        }
        with self.assertLogs("services.leave_adjustment_service", level="WARNING") as captured:
            with self.assertRaises(LeaveAdjustmentValidationError) as ctx:
                validate_and_normalize_extraction(mismatched, leave_date="2026-12-28")

        self.assertIn("Validation mismatch between Table Grid Rows", str(ctx.exception))
        self.assertTrue(any("mismatch" in msg.lower() for msg in captured.output))

    def test_uncertain_extraction_and_missing_date_return_explicit_errors(self):
        with self.assertLogs("services.leave_adjustment_service", level="WARNING"):
            with self.assertRaises(LeaveAdjustmentValidationError) as missing_date_err:
                validate_and_normalize_extraction(_sample_extraction_payload(), leave_date=None)
        self.assertIn("Leave date is missing", str(missing_date_err.exception))

        bad_staff_payload = {
            "Faculty 1 (Applicant)": {
                "Employee ID": "245",
                "Name of the Staff Member": "Dr. K. Anitha",
            },
            "Table Grid Rows": [
                {"raw_period": "1", "periods": [1], "Name of the Staff Member": "RVS Lalitha"},
            ],
            "Expanded Period Adjustments": [
                {"Period": 1, "Name of the Staff Member": "RVS Lalitha"},
            ],
        }
        with self.assertLogs("services.leave_adjustment_service", level="WARNING"):
            with self.assertRaises(LeaveAdjustmentValidationError) as bad_staff_err:
                validate_and_normalize_extraction(bad_staff_payload, leave_date="2026-12-28")
        self.assertIn("Unparseable substitute staff member", str(bad_staff_err.exception))

        low_conf_payload = _sample_extraction_payload(leave_date_value="2026-12-28")
        low_conf_payload["confidence"] = "low"
        low_conf_payload["uncertain_fields"] = ["employee_id"]
        with self.assertLogs("services.leave_adjustment_service", level="WARNING"):
            with self.assertRaises(LeaveAdjustmentValidationError) as low_conf_err:
                validate_and_normalize_extraction(low_conf_payload)
        self.assertEqual(len(low_conf_err.exception.errors), 2)

    def test_extracted_leave_date_is_used_when_present_on_form(self):
        payload = _sample_extraction_payload(leave_date_value="29/12/2026")
        normalized = validate_and_normalize_extraction(payload, leave_date=None)
        self.assertEqual(normalized["leave_date"], date(2026, 12, 29))

    def test_upload_pipeline_accepts_all_four_formats_and_rejects_others(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, ext in enumerate([".png", ".jpg", ".jpeg", ".pdf"], start=1):
                fpath = os.path.join(tmpdir, f"leave_{idx}{ext}")
                Path(fpath).write_bytes(b"dummy-content")
                res = process_leave_form_upload(
                    fpath,
                    self.db,
                    leave_date="2026-12-28",
                    extractor=lambda _p: _sample_extraction_payload(),
                )
                self.assertEqual(res["saved_count"], 4)

            bad_file = os.path.join(tmpdir, "leave_notes.docx")
            Path(bad_file).write_bytes(b"invalid")
            with self.assertRaises(LeaveAdjustmentValidationError):
                process_leave_form_upload(
                    bad_file,
                    self.db,
                    leave_date="2026-12-28",
                    extractor=lambda _p: _sample_extraction_payload(),
                )

    def test_availability_marks_substitutes_and_applicant_busy_only_on_leave_date(self):
        permanent_timetable = [
            {"day_name": "Monday", "faculty_id": "245", "period": 1},
            {"day_name": "Monday", "faculty_id": "245", "period": 2},
            {"day_name": "Monday", "faculty_id": "245", "period": 7},
        ]
        normalized = validate_and_normalize_extraction(
            _sample_extraction_payload(), leave_date="2026-12-28"
        )
        save_leave_adjustments(normalized, self.db, source_filename="leave.pdf")

        leave_monday = date(2026, 12, 28)
        next_monday = date(2027, 1, 4)

        busy_on_leave = _compute_faculty_busy_slots(permanent_timetable, self.db, leave_monday)
        self.assertIn(("361", 1), busy_on_leave)
        self.assertIn(("310", 7), busy_on_leave)
        self.assertIn(("412", 7), busy_on_leave)
        self.assertIn(("245", 1), busy_on_leave)

        busy_next_week = _compute_faculty_busy_slots(permanent_timetable, self.db, next_monday)
        self.assertNotIn(("361", 1), busy_next_week)
        self.assertNotIn(("310", 7), busy_next_week)
        self.assertNotIn(("412", 7), busy_next_week)
        self.assertEqual(len(permanent_timetable), 3)

    @unittest.skipIf(Flask is None, "Flask is not installed in this environment")
    def test_flask_upload_route_and_search_response_shape(self):
        import leave_adjustments as route_mod

        app = Flask(__name__)
        app.secret_key = "test-secret"
        app.register_blueprint(route_mod.leave_adjustments_bp)

        fake_extractor_module = SimpleNamespace(
            parse_leave_form=lambda _path: _sample_extraction_payload()
        )

        with patch.object(route_mod, "get_db_connection", return_value=self.db, create=True), patch.object(
            route_mod, "get_db", return_value=self.db, create=True
        ), patch.dict(sys.modules, {"extract_leave_form": fake_extractor_module}):
            client = app.test_client()
            with client.session_transaction() as sess:
                sess["logged_in"] = True
                sess["authenticated"] = True
                sess["admin"] = True
                sess["admin_logged_in"] = True
                sess["is_admin"] = True
                sess["user"] = "admin"
                sess["username"] = "admin"
                sess["role"] = "admin"
                sess["user_id"] = 1

            resp = client.post(
                "/leave-adjustments/upload",
                data={
                    "leave_date": "2026-12-28",
                    "leave_form": (io.BytesIO(b"%PDF-1.4 sample"), "leave_form.pdf"),
                },
                content_type="multipart/form-data",
                headers={"Accept": "application/json"},
            )
            if resp.status_code == 400:
                resp = client.post(
                    "/leave-adjustments/upload",
                    data={
                        "leave_date": "2026-12-28",
                        "file": (io.BytesIO(b"%PDF-1.4 sample"), "leave_form.pdf"),
                    },
                    content_type="multipart/form-data",
                    headers={"Accept": "application/json"},
                )

            self.assertIn(resp.status_code, (200, 201), resp.get_data(as_text=True))
            body = resp.get_json()
            self.assertIsInstance(body, dict)
            self.assertEqual(body.get("saved_count"), 4)


if __name__ == "__main__":
    unittest.main()