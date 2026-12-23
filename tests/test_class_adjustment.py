from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import os
import tempfile

import openpyxl
import psycopg2
from psycopg2.extras import RealDictCursor
import pytest

from app import app, init_db
from services.adjustment_engine import (
    SlotConflictError,
    TokenAlreadyUsedError,
    TokenExpiredError,
    TokenSecurityError,
    cleanup_expired_adjustments,
    coordinator_review_request,
    create_adjustment_request,
    expire_stale_requests,
    process_faculty_token_action,
)
from services.availability_engine import (
    get_slot_adjustment_notices,
    search_availability,
)
from services.excel_importer import process_excel


def _next_monday(base_date: date) -> date:
    days_ahead = (0 - base_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return base_date + timedelta(days=days_ahead)


@pytest.fixture
def db_conn():
    db_url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not db_url:
        pytest.skip("TEST_DATABASE_URL / DATABASE_URL not set for PostgreSQL integration tests")

    conn = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
    with app.app_context():
        init_db()

    with conn.cursor() as cur:
        cur.execute("TRUNCATE timetable_adjustments, class_adjustment_requests, timetable, faculty RESTART IDENTITY CASCADE;")
        cur.execute(
            """
            INSERT INTO faculty (id, name, weekly_workload, email) VALUES
                ('F101', 'Dr. Faculty One', 1, 'f1@example.edu'),
                ('F102', 'Dr. Faculty Two', 0, 'f2@example.edu'),
                ('F103', 'Dr. Faculty Three', 1, 'f3@example.edu');
            """
        )
        # Faculty-1 teaches Monday Period 2 (10:20 - 11:10); Faculty-2 is free; Faculty-3 teaches Monday Period 2
        cur.execute(
            """
            INSERT INTO timetable (faculty_id, day, period, subject_details, is_occupied) VALUES
                ('F101', 'Monday', 2, 'IV CSE T1 JWB 107 Data Structures', TRUE),
                ('F103', 'Monday', 2, 'IV CSE T2 JWB 108 Operating Systems', TRUE);
            """
        )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def client(db_conn):
    app.config["TESTING"] = True
    app.config["MAIL_OUTBOX"] = []
    with app.test_client() as test_client:
        yield test_client


def test_excel_importer_accepts_emails_sheet(db_conn):
    wb = openpyxl.Workbook()
    ws_tt = wb.active
    ws_tt.title = "Faculty Timetables"
    ws_tt.cell(1, 1, "F201-Prof. Alpha")
    ws_tt.cell(2, 1, "Day / Period")
    ws_tt.cell(3, 1, "Mon")
    ws_tt.cell(3, 3, "III CSE T1 RB 101 DBMS")

    ws_mail = wb.create_sheet("Emails")
    ws_mail.append(["Emp ID", "Name of the Faculty", "Mail ID"])
    ws_mail.append(["F201", "Prof. Alpha", "alpha@adityauniversity.in"])

    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        wb.save(tmp.name)
        tmp_path = tmp.name

    try:
        ok, msg = process_excel(tmp_path, db_conn)
        assert ok is True
        assert "email" in msg.lower()
        with db_conn.cursor() as cur:
            cur.execute("SELECT id, name, email FROM faculty WHERE id = 'F201';")
            row = cur.fetchone()
            assert row["email"] == "alpha@adityauniversity.in"
    finally:
        os.remove(tmp_path)


def test_full_lifecycle_accept_coordinator_approve_and_auto_revert(client, db_conn):
    target_monday = _next_monday(date.today())

    # 1. Faculty-1 submits takeover request for Monday Period 2 (10:20 - 11:10)
    resp = client.post(
        "/adjustments",
        data={
            "requester_faculty_id": "F101",
            "target_faculty_id": "F102",
            "adjustment_date": target_monday.isoformat(),
            "period": "2",
            "reason": "Academic Council Meeting",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert len(app.config["MAIL_OUTBOX"]) == 1
    mail = app.config["MAIL_OUTBOX"][0]
    assert mail["to"] == "f2@example.edu"

    # Before Faculty-2 accepts, Faculty-2 is still free
    free_before = search_availability("Monday", 2, db_conn, target_date=target_monday)
    assert any(f["id"] == "F102" for f in free_before)

    # 2. Faculty-2 clicks signed Accept URL
    accept_path = mail["accept_url"].split("localhost")[-1]
    accept_resp = client.get(accept_path)
    assert accept_resp.status_code == 200
    assert b"FACULTY_ACCEPTED" in accept_resp.data

    # 3. Coordinator logs in and approves
    with client.session_transaction() as sess:
        sess["coordinator_logged_in"] = True
        sess["coordinator_user"] = "admin"

    approve_resp = client.post(
        f"/adjustments/coordinator/{mail['request_uuid']}/approve",
        follow_redirects=True,
    )
    assert approve_resp.status_code == 200

    # 4. Availability search now treats Faculty-2 as occupied & displays explanatory message
    free_during = search_availability("Monday", 2, db_conn, target_date=target_monday)
    assert not any(f["id"] == "F102" for f in free_during)

    notices = get_slot_adjustment_notices("Monday", 2, db_conn, target_date=target_monday)
    assert len(notices) == 1
    assert "Dr. Faculty Two (F102) is adjusting a class in this slot for Dr. Faculty One (F101)" in notices[0]["message"]

    # Individual timetable for Faculty-2 shows busy with Faculty-1's class
    tt_resp = client.get("/faculty/F102")
    assert b"Temporary Class (For Dr. Faculty One" in tt_resp.data

    # Permanent timetable table remains completely unchanged
    with db_conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS cnt FROM timetable WHERE faculty_id = 'F102';")
        assert cur.fetchone()["cnt"] == 0

    # 5. Once Monday 11:10 AM passes, temporary allocation deletes and timetables revert
    after_class_dt = datetime.combine(target_monday, datetime.min.time()).replace(hour=11, minute=11)
    cleanup_expired_adjustments(db_conn, now=after_class_dt)

    free_after = search_availability("Monday", 2, db_conn, target_date=target_monday, now=after_class_dt)
    assert any(f["id"] == "F102" for f in free_after)


def test_rejection_leaves_timetables_untouched_and_invalidates_both_links(client, db_conn):
    target_monday = _next_monday(date.today())
    client.post(
        "/adjustments",
        data={
            "requester_faculty_id": "F101",
            "target_faculty_id": "F102",
            "adjustment_date": target_monday.isoformat(),
            "period": "2",
        },
    )
    mail = app.config["MAIL_OUTBOX"][0]
    reject_path = mail["reject_url"].split("localhost")[-1]
    accept_path = mail["accept_url"].split("localhost")[-1]

    r1 = client.get(reject_path)
    assert r1.status_code == 200
    assert b"FACULTY_REJECTED" in r1.data

    # Replay of accept or reject fails with 410 Gone
    assert client.get(accept_path).status_code == 410
    assert client.get(reject_path).status_code == 410

    # Faculty-2 remains free
    free_list = search_availability("Monday", 2, db_conn, target_date=target_monday)
    assert any(f["id"] == "F102" for f in free_list)


def test_token_forgery_and_expiry_rejected(db_conn):
    target_monday = _next_monday(date.today())
    now_dt = datetime.combine(target_monday - timedelta(days=2), datetime.min.time()).replace(hour=9, minute=0)

    created = create_adjustment_request(
        requester_faculty_id="F101",
        target_faculty_id="F102",
        adjustment_date=target_monday,
        period=2,
        secret_key=app.secret_key,
        db_conn=db_conn,
        ttl_hours=2,
        now=now_dt,
    )

    # Forged signature fails
    tampered = created["accept_token"][:-4] + "XXXX"
    with pytest.raises(TokenSecurityError):
        process_faculty_token_action(tampered, secret_key=app.secret_key, db_conn=db_conn, now=now_dt)

    # Expired token fails and transitions request to EXPIRED
    expired_dt = now_dt + timedelta(hours=3)
    with pytest.raises(TokenExpiredError):
        process_faculty_token_action(created["accept_token"], secret_key=app.secret_key, db_conn=db_conn, now=expired_dt)

    expire_stale_requests(db_conn, now=expired_dt)
    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM class_adjustment_requests WHERE id = %s;", (created["id"],))
        assert cur.fetchone()["status"] == "EXPIRED"


def test_concurrent_acceptance_conflict_enforced(db_conn):
    target_monday = _next_monday(date.today())
    now_dt = datetime.combine(target_monday - timedelta(days=1), datetime.min.time()).replace(hour=10, minute=0)

    # Both F101 and F103 request F102 for the exact same Monday Period 2
    req1 = create_adjustment_request(
        "F101", "F102", target_monday, 2, app.secret_key, db_conn, now=now_dt
    )
    req2 = create_adjustment_request(
        "F103", "F102", target_monday, 2, app.secret_key, db_conn, now=now_dt
    )

    db_url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

    def accept_worker(token_str):
        c = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
        try:
            res = process_faculty_token_action(token_str, app.secret_key, c, now=now_dt)
            return ("OK", res["status"])
        except SlotConflictError:
            return ("CONFLICT", None)
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(accept_worker, [req1["accept_token"], req2["accept_token"]]))

    statuses = [o[0] for o in outcomes]
    assert statuses.count("OK") == 1
    assert statuses.count("CONFLICT") == 1