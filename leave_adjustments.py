import os
import tempfile
import uuid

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
from werkzeug.utils import secure_filename

from services.availability_engine import get_date_adjustments_summary
from services.leave_adjustment_service import (
    DEFAULT_PERIOD_TIMINGS,
    LeaveAdjustmentValidationError,
    delete_leave_adjustment,
    ensure_leave_adjustments_schema,
    list_faculty_choices,
    list_leave_adjustments,
    process_leave_form_upload,
    prune_expired_adjustments,
    update_leave_adjustment,
    upsert_manual_adjustment,
    validate_upload_filename,
)

leave_adjustments_bp = Blueprint(
    "leave_adjustments",
    __name__,
    url_prefix="/leave-adjustments",
)


def _is_admin() -> bool:
    return session.get("coordinator_logged_in") is True


def _get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db_url = (
            os.environ.get("DATABASE_URL")
            or os.environ.get("POSTGRES_URL")
            or os.environ.get("NEON_DATABASE_URL")
        )
        if not db_url:
            raise RuntimeError("Missing DATABASE_URL in environment.")
        import psycopg2
        from psycopg2.extras import RealDictCursor

        db = g._database = psycopg2.connect(
            db_url,
            cursor_factory=RealDictCursor,
        )
    return db


def _wants_json() -> bool:
    if request.args.get("format") == "json":
        return True
    accept = request.accept_mimetypes
    return (
        request.is_json
        or accept.best == "application/json"
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def _render_adjustments_page(db, filter_date: str | None = None):
    ensure_leave_adjustments_schema(db)
    period_timings = current_app.config.get("PERIOD_TIMINGS") or DEFAULT_PERIOD_TIMINGS
    prune_expired_adjustments(db, period_timings=period_timings)
    adjustments = list_leave_adjustments(
        db,
        leave_date=filter_date,
        include_expired=False,
        period_timings=period_timings,
    )
    faculty_list = list_faculty_choices(db)
    return render_template(
        "leave_adjustment_upload.html",
        adjustments=adjustments,
        faculty_list=faculty_list,
        period_timings=period_timings,
        filter_date=filter_date or "",
        is_admin=_is_admin(),
    )


@leave_adjustments_bp.route("", methods=["GET"])
@leave_adjustments_bp.route("/", methods=["GET"])
def index():
    db = _get_db()
    filter_date = request.args.get("leave_date", "").strip() or None
    return _render_adjustments_page(db, filter_date=filter_date)


@leave_adjustments_bp.route("/upload", methods=["GET", "POST"])
def upload_leave_form():
    db = _get_db()
    ensure_leave_adjustments_schema(db)

    if request.method == "POST":
        uploaded = request.files.get("file") or request.files.get("leave_form")
        leave_date = request.form.get("leave_date", "").strip() or None

        if not uploaded or not uploaded.filename:
            err = "Please select a leave form file (.png, .jpg, .jpeg, or .pdf)."
            if _wants_json():
                return jsonify({"ok": False, "errors": [err]}), 400
            flash(err, "warning")
            return redirect(url_for("leave_adjustments.upload_leave_form"))

        original_name = uploaded.filename
        try:
            validate_upload_filename(original_name)
        except LeaveAdjustmentValidationError as exc:
            if _wants_json():
                return jsonify({"ok": False, "errors": exc.errors}), 400
            flash(str(exc), "danger")
            return redirect(url_for("leave_adjustments.upload_leave_form"))

        upload_dir = current_app.config.get(
            "UPLOAD_DIR",
            os.path.join(tempfile.gettempdir(), "cse_timetable_uploads"),
        )
        os.makedirs(upload_dir, exist_ok=True)
        safe_name = secure_filename(original_name) or f"leave_form{os.path.splitext(original_name)[1].lower()}"
        temp_path = os.path.join(upload_dir, f"{uuid.uuid4().hex}_{safe_name}")
        uploaded.save(temp_path)

        try:
            extractor = current_app.config.get("LEAVE_FORM_EXTRACTOR")
            summary = process_leave_form_upload(
                file_path=temp_path,
                db_conn=db,
                leave_date=leave_date,
                extractor=extractor,
                source_filename=original_name,
            )
        except LeaveAdjustmentValidationError as exc:
            if _wants_json():
                return jsonify({"ok": False, "errors": exc.errors}), 422
            flash(f"Validation failed: {exc}", "danger")
            return redirect(url_for("leave_adjustments.upload_leave_form"))
        except Exception as exc:
            if _wants_json():
                return jsonify({"ok": False, "errors": [f"Extraction failed: {exc}"]}), 500
            flash(f"Leave form processing failed: {exc}", "danger")
            return redirect(url_for("leave_adjustments.upload_leave_form"))
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

        if _wants_json():
            serialized = []
            for row in summary["adjustments"]:
                item = dict(row)
                if hasattr(item.get("leave_date"), "isoformat"):
                    item["leave_date"] = item["leave_date"].isoformat()
                serialized.append(item)
            return jsonify({
                "ok": True,
                **summary,
                "adjustments": serialized,
            }), 201

        flash(
            f"Saved {summary['saved_count']} temporary class adjustment(s) for "
            f"{summary['applicant_name']} ({summary['applicant_faculty_id']}) "
            f"on {summary['leave_date']}.",
            "success",
        )
        return redirect(url_for("leave_adjustments.upload_leave_form"))

    filter_date = request.args.get("leave_date", "").strip() or None
    return _render_adjustments_page(db, filter_date=filter_date)


@leave_adjustments_bp.route("/manual", methods=["POST"])
def add_manual_adjustment():
    db = _get_db()
    ensure_leave_adjustments_schema(db)
    leave_date = request.form.get("leave_date", "").strip()
    period = request.form.get("period", "").strip()
    applicant_id = request.form.get("applicant_faculty_id", "").strip()
    substitute_id = request.form.get("substitute_faculty_id", "").strip()

    try:
        saved = upsert_manual_adjustment(
            db_conn=db,
            leave_date=leave_date,
            period=period,
            applicant_faculty_id=applicant_id,
            substitute_faculty_id=substitute_id,
        )
    except LeaveAdjustmentValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("leave_adjustments.upload_leave_form"))

    flash(
        f"Saved adjustment for {saved.get('leave_date')} Period {saved.get('period')}: "
        f"{saved.get('substitute_name')} ({saved.get('substitute_faculty_id')}) covering for "
        f"{saved.get('applicant_name')} ({saved.get('applicant_faculty_id')}).",
        "success",
    )
    return redirect(url_for("leave_adjustments.upload_leave_form"))


@leave_adjustments_bp.route("/<int:adjustment_id>/edit", methods=["POST"])
def edit_adjustment_route(adjustment_id: int):
    db = _get_db()
    ensure_leave_adjustments_schema(db)
    leave_date = request.form.get("leave_date", "").strip()
    period = request.form.get("period", "").strip()
    applicant_id = request.form.get("applicant_faculty_id", "").strip()
    substitute_id = request.form.get("substitute_faculty_id", "").strip()
    period_timings = current_app.config.get("PERIOD_TIMINGS") or DEFAULT_PERIOD_TIMINGS

    try:
        updated = update_leave_adjustment(
            db_conn=db,
            adjustment_id=adjustment_id,
            leave_date=leave_date,
            period=period,
            applicant_faculty_id=applicant_id,
            substitute_faculty_id=substitute_id,
            period_timings=period_timings,
        )
    except LeaveAdjustmentValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("leave_adjustments.upload_leave_form"))

    flash(
        f"Updated adjustment #{adjustment_id}: {updated.get('leave_date')} Period {updated.get('period')} -> "
        f"{updated.get('substitute_name')} ({updated.get('substitute_faculty_id')}).",
        "success",
    )
    return redirect(url_for("leave_adjustments.upload_leave_form"))


@leave_adjustments_bp.route("/<int:adjustment_id>/delete", methods=["POST"])
def delete_adjustment_route(adjustment_id: int):
    if not _is_admin():
        msg = "Only administrators are allowed to delete class adjustments."
        if _wants_json():
            return jsonify({"ok": False, "errors": [msg]}), 403
        flash(msg, "danger")
        return redirect(url_for("leave_adjustments.upload_leave_form"))

    db = _get_db()
    ensure_leave_adjustments_schema(db)
    period_timings = current_app.config.get("PERIOD_TIMINGS") or DEFAULT_PERIOD_TIMINGS

    try:
        delete_leave_adjustment(
            db,
            adjustment_id,
            is_admin=True,
            period_timings=period_timings,
        )
    except LeaveAdjustmentValidationError as exc:
        if _wants_json():
            return jsonify({"ok": False, "errors": exc.errors}), 403
        flash(str(exc), "danger")
        return redirect(url_for("leave_adjustments.upload_leave_form"))

    if _wants_json():
        return jsonify({"ok": True, "deleted_id": adjustment_id}), 200
    flash(f"Removed temporary adjustment #{adjustment_id}.", "info")
    return redirect(url_for("leave_adjustments.upload_leave_form"))


@leave_adjustments_bp.route("/api/by-date", methods=["GET"])
def api_adjustments_by_date():
    db = _get_db()
    ensure_leave_adjustments_schema(db)
    target_date = request.args.get("date", "").strip()
    period_raw = request.args.get("period", "").strip()
    period_val = int(period_raw) if period_raw.isdigit() else None
    period_timings = current_app.config.get("PERIOD_TIMINGS") or DEFAULT_PERIOD_TIMINGS

    items = get_date_adjustments_summary(
        db,
        target_date=target_date,
        period=period_val,
        period_timings=period_timings,
    )
    for item in items:
        if hasattr(item.get("leave_date"), "isoformat"):
            item["leave_date"] = item["leave_date"].isoformat()
    return jsonify({"ok": True, "adjustments": items})