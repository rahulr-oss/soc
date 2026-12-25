from datetime import date, timedelta
import os
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from services.adjustment_engine import (
    AdjustmentError,
    SlotConflictError,
    TokenAlreadyUsedError,
    TokenExpiredError,
    TokenNotFoundError,
    ValidationError,
    coordinator_review_request,
    create_adjustment_request,
    delete_adjustment_request,
    expire_stale_requests,
    get_day_name,
    get_local_now,
    get_request_by_approval_token,
    parse_adjustment_date,
    record_approval_link_decision,
    revoke_adjustment_request,
)
from services.availability_engine import search_availability

class_adjustment_bp = Blueprint("class_adjustment", __name__, url_prefix="/adjustments")


def _db():
    db = getattr(g, "_database", None)
    if db is None:
        db_url = (
            os.environ.get("DATABASE_URL")
            or os.environ.get("POSTGRES_URL")
            or os.environ.get("NEON_DATABASE_URL")
        )
        if not db_url:
            raise RuntimeError("Missing DATABASE_URL in environment.")
        db = g._database = psycopg2.connect(
            db_url,
            cursor_factory=RealDictCursor,
        )
    return db


def _period_timings():
    return current_app.config.get(
        "PERIOD_TIMINGS",
        {
            1: "09:30 - 10:20",
            2: "10:20 - 11:10",
            3: "11:20 - 12:10",
            4: "12:10 - 01:10 (Lunch)",
            5: "01:10 - 02:00",
            6: "02:00 - 02:50",
            7: "03:00 - 03:50",
            8: "03:50 - 04:30",
        },
    )


def _external_url(endpoint, **values):
    base_url = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if base_url:
        return f"{base_url}{url_for(endpoint, **values)}"
    return url_for(endpoint, _external=True, **values)


def _build_approval_url(record) -> str | None:
    """Shareable link, only while the request is still waiting for Faculty-2."""
    if record["status"] != "PENDING_FACULTY" or not record.get("approval_token"):
        return None
    return _external_url("class_adjustment.respond_to_link", token=record["approval_token"])


def _default_working_date() -> str:
    today = get_local_now().date()
    if today.weekday() == 6:  # Sunday -> Monday
        today = today + timedelta(days=1)
    return today.isoformat()


@class_adjustment_bp.route("", methods=["GET", "POST"])
def index():
    db = _db()
    expire_stale_requests(db)

    if request.method == "POST":
        requester_id = request.form.get("requester_faculty_id", "").strip()
        target_id = request.form.get("target_faculty_id", "").strip()
        adj_date_raw = request.form.get("adjustment_date", "").strip()
        period_raw = request.form.get("period", "").strip()
        reason = request.form.get("reason", "").strip()

        try:
            created = create_adjustment_request(
                requester_faculty_id=requester_id,
                target_faculty_id=target_id,
                adjustment_date=adj_date_raw,
                period=int(period_raw) if period_raw else 0,
                secret_key=current_app.secret_key,
                db_conn=db,
                reason=reason,
            )

            flash(
                f"Takeover request created for {created['target_name']}. "
                "Copy the approval link and share it with them.",
                "success",
            )

            return redirect(
                url_for("class_adjustment.request_status", request_uuid=created["request_uuid"])
            )

        except AdjustmentError as exc:
            flash(str(exc), "danger")

    with db.cursor() as cursor:
        cursor.execute("SELECT id, name, email FROM faculty ORDER BY name ASC;")
        all_faculty = cursor.fetchall()

        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name
            FROM class_adjustment_requests r
            JOIN faculty req_f ON req_f.id = r.requester_faculty_id
            JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
            WHERE r.status = 'FACULTY_ACCEPTED'
            ORDER BY r.adjustment_date ASC, r.period ASC, r.faculty_responded_at ASC;
            """
        )
        coordinator_queue = cursor.fetchall()

        cursor.execute(
            """
            SELECT a.*,
                   r.request_uuid,
                   orig_f.name AS original_faculty_name,
                   sub_f.name AS faculty_name
            FROM timetable_adjustments a
            JOIN class_adjustment_requests r ON r.id = a.request_id
            JOIN faculty orig_f ON orig_f.id = a.original_faculty_id
            JOIN faculty sub_f ON sub_f.id = a.faculty_id
            ORDER BY a.adjustment_date ASC, a.period ASC;
            """
        )
        active_adjustments = cursor.fetchall()

        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name
            FROM class_adjustment_requests r
            JOIN faculty req_f ON req_f.id = r.requester_faculty_id
            JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
            ORDER BY r.created_at DESC
            LIMIT 20;
            """
        )
        recent_requests = [dict(row) for row in cursor.fetchall()]

    for item in recent_requests:
        item["approval_url"] = _build_approval_url(item)

    return render_template(
        "class_adjustment.html",
        all_faculty=all_faculty,
        default_date=_default_working_date(),
        coordinator_queue=coordinator_queue,
        active_adjustments=active_adjustments,
        recent_requests=recent_requests,
    )


@class_adjustment_bp.route("/slot-preview", methods=["GET"])
def slot_preview():
    """Return Faculty-1's class in the selected date & period plus eligible free Faculty-2 list."""
    db = _db()
    expire_stale_requests(db)

    faculty_id = request.args.get("faculty_id", "").strip()
    raw_date = request.args.get("date", "").strip()
    raw_period = request.args.get("period", "").strip()

    try:
        adj_date = parse_adjustment_date(raw_date)
        day_name = get_day_name(adj_date)
        period_num = int(raw_period)
        if period_num not in _period_timings() or period_num == 4:
            raise ValidationError("Invalid period.")
    except AdjustmentError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    scheduled_class = None
    if faculty_id:
        with db.cursor() as cursor:
            cursor.execute(
                """
                SELECT subject_details
                FROM timetable
                WHERE faculty_id = %s AND day = %s AND period = %s AND is_occupied = TRUE;
                """,
                (faculty_id, day_name, period_num),
            )
            row = cursor.fetchone()
            if row:
                scheduled_class = row["subject_details"]

    free_faculty = search_availability(day_name, period_num, db, target_date=adj_date)
    eligible_targets = [
        {
            "id": f["id"],
            "name": f["name"],
            "day_workload": f["day_workload"],
            "has_email": bool(f.get("email")),
        }
        for f in free_faculty
        if f["id"] != faculty_id
    ]

    return jsonify(
        {
            "ok": True,
            "day_of_week": day_name,
            "scheduled_class": scheduled_class,
            "eligible_targets": eligible_targets,
        }
    )


def _render_respond(status_code=200, req=None, error_message=None, error_code=None,
                    already_answered=False, just_submitted=False):
    default_responder = (
        session.get("coordinator_user", "").strip()
        if session.get("coordinator_logged_in")
        else ""
    )
    return render_template(
        "adjustment_respond.html",
        req=req,
        error_message=error_message,
        error_code=error_code,
        already_answered=already_answered,
        just_submitted=just_submitted,
        default_responder=default_responder,
    ), status_code


@class_adjustment_bp.route("/respond/<token>", methods=["GET", "POST"])
def respond_to_link(token: str):
    """Unauthenticated shareable approval page for Faculty-2's Accept/Reject decision."""
    db = _db()

    try:
        if request.method == "GET":
            record = get_request_by_approval_token(token=token, db_conn=db)
            return _render_respond(
                req=record, already_answered=record["status"] != "PENDING_FACULTY"
            )

        responded_by = request.form.get("responded_by", "").strip()
        if not responded_by and session.get("coordinator_logged_in"):
            responded_by = session.get("coordinator_user", "").strip()

        updated = record_approval_link_decision(
            token=token,
            decision=request.form.get("decision", ""),
            db_conn=db,
            message=request.form.get("response_message", ""),
            responded_by=responded_by,
        )
        return _render_respond(req=updated, just_submitted=True)

    except TokenNotFoundError as exc:
        return _render_respond(404, error_message=str(exc), error_code="NOT_FOUND")

    except TokenAlreadyUsedError as exc:
        return _render_respond(
            410,
            req=exc.request_record,
            error_message=str(exc),
            error_code="ALREADY_ANSWERED",
            already_answered=True,
        )

    except TokenExpiredError as exc:
        return _render_respond(410, error_message=str(exc), error_code="EXPIRED")

    except SlotConflictError as exc:
        return _render_respond(409, error_message=str(exc), error_code="CONFLICT")

    except ValidationError as exc:
        # An unknown token must stay a 404, even with a bad decision value
        try:
            record = get_request_by_approval_token(token=token, db_conn=db)
        except TokenNotFoundError as missing:
            return _render_respond(404, error_message=str(missing), error_code="NOT_FOUND")
        return _render_respond(
            400,
            req=record,
            error_message=str(exc),
            error_code="VALIDATION_ERROR",
            already_answered=record["status"] != "PENDING_FACULTY",
        )


@class_adjustment_bp.route("/status/<request_uuid>", methods=["GET"])
def request_status(request_uuid: str):
    db = _db()
    expire_stale_requests(db)

    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name,
                   tgt_f.email AS target_email,
                   tgt_f.phone AS target_phone
            FROM class_adjustment_requests r
            JOIN faculty req_f ON req_f.id = r.requester_faculty_id
            JOIN faculty tgt_f ON tgt_f.id = r.target_faculty_id
            WHERE r.request_uuid = %s;
            """,
            (request_uuid.strip(),),
        )
        req_row = cursor.fetchone()

    if not req_row:
        return render_template(
            "adjustment_status.html",
            req=None,
            approval_url=None,
            error_message="Adjustment request was not found.",
            error_code="NOT_FOUND",
        ), 404

    req_dict = dict(req_row)

    return render_template(
        "adjustment_status.html",
        req=req_dict,
        approval_url=_build_approval_url(req_dict),
        error_message=None,
        error_code=None,
    )


@class_adjustment_bp.route("/coordinator/<request_uuid>/<decision>", methods=["POST"])
def coordinator_decide(request_uuid: str, decision: str):
    if session.get("coordinator_logged_in") is not True:
        flash("Please log in as coordinator to approve class adjustments.", "warning")
        return redirect(url_for("login", next=url_for("class_adjustment.index")))

    db = _db()
    note = request.form.get("coordinator_note", "").strip()
    try:
        updated = coordinator_review_request(
            request_uuid=request_uuid,
            decision=decision,
            coordinator_username=session.get("coordinator_user", "coordinator"),
            db_conn=db,
            note=note,
        )
        if updated["status"] == "APPROVED":
            flash(
                f"Approved: {updated['target_name']} will cover {updated['requester_name']}'s class on "
                f"{updated['adjustment_date']} (Period {updated['period']}).",
                "success",
            )
        else:
            flash("Class adjustment request declined by coordinator.", "info")
    except AdjustmentError as exc:
        flash(str(exc), "danger")

    return redirect(url_for("class_adjustment.index"))


@class_adjustment_bp.route("/revoke/<request_uuid>", methods=["POST"])
def revoke_request(request_uuid: str):
    db = _db()
    is_coordinator = session.get("coordinator_logged_in") is True
    actor = session.get("coordinator_user", "coordinator") if is_coordinator else "faculty"
    reason = request.form.get("reason", "").strip()
    next_url = request.form.get("next", "").strip()
    # Only allow paths on this site ("//host" and "/\\host" lead elsewhere)
    if not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url:
        next_url = url_for("class_adjustment.index")

    try:
        updated = revoke_adjustment_request(
            request_uuid=request_uuid,
            db_conn=db,
            revoked_by=actor,
            reason=reason,
            requester_faculty_id=request.form.get("requester_faculty_id", "").strip(),
            bypass_emp_check=is_coordinator,
        )
        flash(
            f"Revoked adjustment for {updated['requester_name']} ({updated['adjustment_date']}, "
            f"Period {updated['period']}). Both timetables are restored.",
            "info",
        )
    except AdjustmentError as exc:
        flash(str(exc), "danger")

    return redirect(next_url)


@class_adjustment_bp.route("/delete/<request_uuid>", methods=["POST"])
def delete_request(request_uuid: str):
    if session.get("coordinator_logged_in") is not True:
        flash("Please log in as coordinator to delete adjustment records.", "warning")
        return redirect(url_for("login", next=url_for("class_adjustment.index")))

    next_url = request.form.get("next", "").strip()
    # Only allow paths on this site ("//host" and "/\\host" lead elsewhere)
    if not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url:
        next_url = url_for("class_adjustment.index")

    try:
        deleted = delete_adjustment_request(request_uuid=request_uuid, db_conn=_db())
        flash(
            f"Deleted adjustment record ({deleted['requester_name']} → {deleted['target_name']}, "
            f"{deleted['adjustment_date']} Period {deleted['period']}).",
            "info",
        )
    except AdjustmentError as exc:
        flash(str(exc), "danger")

    return redirect(next_url)


@class_adjustment_bp.route("/maintenance/expire", methods=["POST"])
def run_expiration_maintenance():
    if session.get("coordinator_logged_in") is not True:
        return jsonify({"error": "Unauthorized"}), 401
    summary = expire_stale_requests(_db())
    return jsonify({"ok": True, **summary})
