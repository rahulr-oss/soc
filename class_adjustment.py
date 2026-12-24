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
    TokenSecurityError,
    ValidationError,
    coordinator_review_request,
    create_adjustment_request,
    expire_stale_requests,
    get_day_name,
    get_local_now,
    parse_adjustment_date,
    process_faculty_token_action,
    revoke_adjustment_request,
)
from services.availability_engine import search_availability
from services.email_service import send_adjustment_request_email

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


def _default_working_date() -> str:
    today = get_local_now().date()
    if today.weekday() == 6:  # Sunday -> Monday
        today = today + timedelta(days=1)
    return today.isoformat()


@class_adjustment_bp.route("", methods=["GET", "POST"])
def index():
    db = _db()
    expire_stale_requests(db)
    timings = _period_timings()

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

            accept_url = _external_url(
                "class_adjustment.respond_to_token",
                token=created["accept_token"],
            )
            reject_url = _external_url(
                "class_adjustment.respond_to_token",
                token=created["reject_token"],
            )
            period_label = timings.get(int(created["period"]), f"Period {created['period']}")

            sent, mail_error = send_adjustment_request_email(
                request_record=created,
                accept_url=accept_url,
                reject_url=reject_url,
                period_timing=period_label,
                app_config=current_app.config,
            )

            if sent:
                flash(
                    f"Takeover request submitted and emailed to {created['target_name']} ({created['target_email']}).",
                    "success",
                )
            else:
                session[f"adj_links_{created['request_uuid']}"] = {
                    "accept_url": accept_url,
                    "reject_url": reject_url,
                }
                flash(
                    f"Takeover request recorded for {created['target_name']}, but email failed: {mail_error}",
                    "warning",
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
                   orig_f.name AS original_faculty_name,
                   sub_f.name AS faculty_name
            FROM timetable_adjustments a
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
        recent_requests = cursor.fetchall()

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


@class_adjustment_bp.route("/respond/<path:token>", methods=["GET", "POST"])
def respond_to_token(token: str):
    """Unauthenticated, signed, single-use endpoint for Faculty-2 Accept/Reject email actions."""
    db = _db()
    try:
        updated = process_faculty_token_action(
            token=token,
            secret_key=current_app.secret_key,
            db_conn=db,
        )
        return render_template(
            "adjustment_status.html",
            req=updated,
            error_message=None,
            error_code=None,
        ), 200

    except TokenAlreadyUsedError as exc:
        return render_template(
            "adjustment_status.html",
            req=None,
            error_message=str(exc),
            error_code="ALREADY_USED",
        ), 410

    except TokenExpiredError as exc:
        return render_template(
            "adjustment_status.html",
            req=None,
            error_message=str(exc),
            error_code="EXPIRED",
        ), 410

    except SlotConflictError as exc:
        return render_template(
            "adjustment_status.html",
            req=None,
            error_message=str(exc),
            error_code="CONFLICT",
        ), 409

    except TokenSecurityError as exc:
        return render_template(
            "adjustment_status.html",
            req=None,
            error_message=str(exc),
            error_code="INVALID_TOKEN",
        ), 400


@class_adjustment_bp.route("/status/<request_uuid>", methods=["GET"])
def request_status(request_uuid: str):
    db = _db()
    expire_stale_requests(db)

    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT r.*,
                   req_f.name AS requester_name,
                   tgt_f.name AS target_name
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
            error_message="Adjustment request was not found.",
            error_code="NOT_FOUND",
        ), 404

    fallback_links = (
        session.get(f"adj_links_{request_uuid.strip()}")
        if req_row["status"] == "PENDING_FACULTY"
        else None
    )

    return render_template(
        "adjustment_status.html",
        req=dict(req_row),
        fallback_links=fallback_links,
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
    emp_id_input = request.form.get("requester_faculty_id", "").strip()
    is_coordinator = session.get("coordinator_logged_in") is True
    next_page = request.form.get("next", "").strip()

    try:
        updated = revoke_adjustment_request(
            request_uuid=request_uuid,
            requester_faculty_id=emp_id_input,
            db_conn=db,
            bypass_emp_check=is_coordinator,
        )
        flash(
            f"Revoked class adjustment request for {updated['adjustment_date']} "
            f"(Period {updated['period']}). Both timetables are normal.",
            "info",
        )
    except AdjustmentError as exc:
        flash(str(exc), "danger")

    if next_page == "index":
        return redirect(url_for("class_adjustment.index"))
    return redirect(
        url_for("class_adjustment.request_status", request_uuid=request_uuid.strip())
    )


@class_adjustment_bp.route("/maintenance/expire", methods=["POST"])
def run_expiration_maintenance():
    if session.get("coordinator_logged_in") is not True:
        return jsonify({"error": "Unauthorized"}), 401
    summary = expire_stale_requests(_db())
    return jsonify({"ok": True, **summary})