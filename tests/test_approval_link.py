from datetime import date, datetime, timedelta
import unittest
from flask import Flask, g

from class_adjustment import class_adjustment_bp
from services.adjustment_engine import (
    create_adjustment_request,
    generate_approval_token,
)


class FakeCursor:
    """In-memory cursor emulating the PostgreSQL queries used by class_adjustment."""

    def __init__(self, store):
        self.store = store
        self._results = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql, params=None):
        params = params or ()
        normalized = " ".join(sql.split())
        self._results = []
        self.rowcount = 0

        if normalized.startswith("DELETE FROM timetable_adjustments"):
            self._results = []
        elif normalized.startswith("UPDATE class_adjustment_requests SET status = 'EXPIRED'"):
            self.rowcount = 0
        elif "FROM class_adjustment_requests WHERE status = 'FACULTY_ACCEPTED'" in normalized:
            self._results = []
        elif normalized.startswith("SELECT id, name, email FROM faculty WHERE id = %s"):
            fac = self.store["faculty"].get(params[0])
            self._results = [dict(fac)] if fac else []
        elif normalized.startswith("SELECT subject_details, is_occupied FROM timetable"):
            fid, day, period = params
            slot = self.store["timetable"].get((fid, day, period))
            self._results = [dict(slot)] if (slot and slot.get("is_occupied")) else []
        elif normalized.startswith("SELECT id FROM timetable WHERE faculty_id = %s"):
            fid, day, period = params
            slot = self.store["timetable"].get((fid, day, period))
            self._results = [{"id": 1}] if (slot and slot.get("is_occupied")) else []
        elif "FROM timetable_adjustments" in normalized:
            self._results = []
        elif "FROM class_adjustment_requests" in normalized and "WHERE r.approval_token = %s" in normalized:
            token = params[0]
            for req in self.store["requests"]:
                if req["approval_token"] == token:
                    row = dict(req)
                    row["requester_name"] = self.store["faculty"][req["requester_faculty_id"]]["name"]
                    row["target_name"] = self.store["faculty"][req["target_faculty_id"]]["name"]
                    self._results = [row]
                    break
        elif "FROM class_adjustment_requests" in normalized and "WHERE r.request_uuid = %s" in normalized:
            req_uuid = params[0]
            for req in self.store["requests"]:
                if req["request_uuid"] == req_uuid:
                    row = dict(req)
                    row["requester_name"] = self.store["faculty"][req["requester_faculty_id"]]["name"]
                    row["target_name"] = self.store["faculty"][req["target_faculty_id"]]["name"]
                    self._results = [row]
                    break
        elif "FROM class_adjustment_requests" in normalized and "status IN ('FACULTY_ACCEPTED', 'APPROVED')" in normalized:
            self._results = []
        elif "FROM class_adjustment_requests" in normalized and "status = 'PENDING_FACULTY'" in normalized:
            req_id, tgt_id, adj_date, period = params
            self._results = [
                {"id": r["id"]}
                for r in self.store["requests"]
                if r["requester_faculty_id"] == req_id
                and r["target_faculty_id"] == tgt_id
                and r["adjustment_date"] == adj_date
                and r["period"] == period
                and r["status"] == "PENDING_FACULTY"
            ]
        elif normalized.startswith("INSERT INTO class_adjustment_requests"):
            (
                request_uuid,
                req_id,
                tgt_id,
                adj_date,
                day_of_week,
                period_num,
                subject_details,
                reason,
                approval_token,
                accept_hash,
                reject_hash,
                token_expires_at,
                created_at,
                updated_at,
            ) = params
            new_row = {
                "id": len(self.store["requests"]) + 1,
                "request_uuid": request_uuid,
                "requester_faculty_id": req_id,
                "target_faculty_id": tgt_id,
                "adjustment_date": adj_date,
                "day_of_week": day_of_week,
                "period": period_num,
                "subject_details": subject_details,
                "reason": reason,
                "status": "PENDING_FACULTY",
                "approval_token": approval_token,
                "accept_token_hash": accept_hash,
                "reject_token_hash": reject_hash,
                "token_expires_at": token_expires_at,
                "token_used_at": None,
                "faculty_responded_at": None,
                "faculty_response_message": "",
                "responded_by": "",
                "created_at": created_at,
                "updated_at": updated_at,
            }
            self.store["requests"].append(new_row)
            self._results = [dict(new_row)]
        elif normalized.startswith("UPDATE class_adjustment_requests SET status = 'FACULTY_ACCEPTED'"):
            msg, resp_by, used_at, resp_at, upd_at, row_id = params
            for r in self.store["requests"]:
                if r["id"] == row_id:
                    r.update(
                        {
                            "status": "FACULTY_ACCEPTED",
                            "faculty_response_message": msg,
                            "responded_by": resp_by,
                            "token_used_at": used_at,
                            "faculty_responded_at": resp_at,
                            "updated_at": upd_at,
                        }
                    )
                    self._results = [dict(r)]
                    break
        elif normalized.startswith("UPDATE class_adjustment_requests SET status = 'FACULTY_REJECTED'"):
            msg, resp_by, used_at, resp_at, upd_at, row_id = params
            for r in self.store["requests"]:
                if r["id"] == row_id:
                    r.update(
                        {
                            "status": "FACULTY_REJECTED",
                            "faculty_response_message": msg,
                            "responded_by": resp_by,
                            "token_used_at": used_at,
                            "faculty_responded_at": resp_at,
                            "updated_at": upd_at,
                        }
                    )
                    self._results = [dict(r)]
                    break

    def fetchone(self):
        return self._results[0] if self._results else None

    def fetchall(self):
        return list(self._results)


class FakeConn:
    def __init__(self, store):
        self.store = store
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self.store)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class ApprovalLinkFeatureTests(unittest.TestCase):
    def setUp(self):
        tomorrow = date.today() + timedelta(days=1)
        if tomorrow.weekday() == 6:  # Skip Sunday
            tomorrow = tomorrow + timedelta(days=1)
        self.target_date = tomorrow
        day_name = tomorrow.strftime("%A")

        self.store = {
            "faculty": {
                "6848": {"id": "6848", "name": "RAPAKA RAHUL", "email": ""},
                "6901": {"id": "6901", "name": "ARASADA RAKESH", "email": ""},
                "5283": {"id": "5283", "name": "KONALA PADMAVATHI", "email": ""},
            },
            "timetable": {
                ("6848", day_name, 3): {
                    "subject_details": "IV MI T2 RB 220 ToC",
                    "is_occupied": True,
                }
            },
            "requests": [],
        }
        self.db = FakeConn(self.store)

        self.app = Flask(__name__, template_folder="templates")
        self.app.secret_key = "test-secret-key"
        self.app.config["TESTING"] = True
        self.app.register_blueprint(class_adjustment_bp)

        @self.app.before_request
        def bind_db():
            g._database = self.db

        @self.app.context_processor
        def inject_globals():
            return {
                "show_import_module": False,
                "coordinator_logged_in": False,
                "coordinator_user": "",
                "period_timings": {3: "11:20 - 12:10"},
            }

        @self.app.route("/")
        def home():
            return "home"

        @self.app.route("/timetable")
        def timetable_search():
            return "timetable"

        @self.app.route("/room-availability")
        def room_availability():
            return "rooms"

        @self.app.route("/login")
        def login():
            return "login"

        self.client = self.app.test_client()

    def test_token_generation_is_unique_unguessable_and_non_sequential(self):
        t1 = generate_approval_token()
        t2 = generate_approval_token()
        self.assertNotEqual(t1, t2)
        self.assertGreaterEqual(len(t1), 32)
        self.assertFalse(t1.isdigit())

        req1 = create_adjustment_request(
            requester_faculty_id="6848",
            target_faculty_id="6901",
            adjustment_date=self.target_date,
            period=3,
            secret_key=self.app.secret_key,
            db_conn=self.db,
            now=datetime.combine(self.target_date, datetime.min.time()),
        )
        req2 = create_adjustment_request(
            requester_faculty_id="6848",
            target_faculty_id="5283",
            adjustment_date=self.target_date,
            period=3,
            secret_key=self.app.secret_key,
            db_conn=self.db,
            now=datetime.combine(self.target_date, datetime.min.time()),
        )
        self.assertNotEqual(req1["approval_token"], req2["approval_token"])
        self.assertGreaterEqual(len(req1["approval_token"]), 32)

    def test_valid_decision_submission_and_outcome_visibility(self):
        created = create_adjustment_request(
            requester_faculty_id="6848",
            target_faculty_id="6901",
            adjustment_date=self.target_date,
            period=3,
            secret_key=self.app.secret_key,
            db_conn=self.db,
            reason="Attending academic audit",
            now=datetime.combine(self.target_date, datetime.min.time()),
        )
        token = created["approval_token"]

        # Request view exposes one-click shareable link
        status_get = self.client.get(f"/adjustments/status/{created['request_uuid']}")
        self.assertEqual(status_get.status_code, 200)
        self.assertIn(f"/adjustments/respond/{token}".encode(), status_get.data)
        self.assertIn(b"Copy Link", status_get.data)

        # Faculty-2 opens approval link without logging in
        link_get = self.client.get(f"/adjustments/respond/{token}")
        self.assertEqual(link_get.status_code, 200)
        self.assertIn(b"RAPAKA RAHUL", link_get.data)
        self.assertIn(b'name="response_message"', link_get.data)

        # Faculty-2 submits Accept + optional message
        submit_resp = self.client.post(
            f"/adjustments/respond/{token}",
            data={
                "decision": "accept",
                "response_message": "Happy to cover Period 3.",
                "responded_by": "ARASADA RAKESH (6901)",
            },
        )
        self.assertEqual(submit_resp.status_code, 200)
        self.assertIn(b"FACULTY_ACCEPTED", submit_resp.data)
        self.assertIn(b"Happy to cover Period 3.", submit_resp.data)

        stored = self.store["requests"][0]
        self.assertEqual(stored["status"], "FACULTY_ACCEPTED")
        self.assertEqual(stored["faculty_response_message"], "Happy to cover Period 3.")
        self.assertEqual(stored["responded_by"], "ARASADA RAKESH (6901)")
        self.assertIsNotNone(stored["faculty_responded_at"])

        # Faculty-1 sees the recorded outcome on the request view
        outcome_view = self.client.get(f"/adjustments/status/{created['request_uuid']}")
        self.assertEqual(outcome_view.status_code, 200)
        self.assertIn(b"FACULTY_ACCEPTED", outcome_view.data)
        self.assertIn(b"Happy to cover Period 3.", outcome_view.data)

    def test_second_submission_on_same_link_is_rejected_and_preserves_original_response(self):
        created = create_adjustment_request(
            requester_faculty_id="6848",
            target_faculty_id="6901",
            adjustment_date=self.target_date,
            period=3,
            secret_key=self.app.secret_key,
            db_conn=self.db,
            now=datetime.combine(self.target_date, datetime.min.time()),
        )
        token = created["approval_token"]

        first = self.client.post(
            f"/adjustments/respond/{token}",
            data={"decision": "accept", "response_message": "Confirmed."},
        )
        self.assertEqual(first.status_code, 200)

        # Second attempt to change decision to reject
        second = self.client.post(
            f"/adjustments/respond/{token}",
            data={"decision": "reject", "response_message": "Changed my mind."},
        )
        self.assertEqual(second.status_code, 410)
        self.assertIn(b"already been answered", second.data)
        self.assertIn(b"Confirmed.", second.data)
        self.assertEqual(self.store["requests"][0]["status"], "FACULTY_ACCEPTED")
        self.assertEqual(self.store["requests"][0]["faculty_response_message"], "Confirmed.")

        # Subsequent GET shows recorded response and omits Accept/Reject submit controls
        revisit = self.client.get(f"/adjustments/respond/{token}")
        self.assertEqual(revisit.status_code, 200)
        self.assertIn(b"already been answered", revisit.data)
        self.assertNotIn(b'value="accept"', revisit.data)

    def test_invalid_or_unknown_token_returns_not_found(self):
        get_resp = self.client.get("/adjustments/respond/unknown-nonexistent-token-12345")
        self.assertEqual(get_resp.status_code, 404)

        post_resp = self.client.post(
            "/adjustments/respond/unknown-nonexistent-token-12345",
            data={"decision": "accept"},
        )
        self.assertEqual(post_resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()