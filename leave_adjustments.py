import os
import tempfile
import uuid
from functools import wraps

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

from services.leave_adjustment_service import (
    LeaveAdjustmentValidationError,
    list_leave_adjustments,
    process_leave_form_upload,
    validate_upload_filename,
)

leave_adjustments_bp = Blueprint(
    "leave_adjustments",
    __name__,
    url_prefix="/leave-adjustments",
)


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


def _require_coordinator(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if session.get("coordinator_logged_in") is not True:
            if _wants_json():
                return jsonify({"ok": False, "error": "Coordinator login required."}), 401
            flash("Please log in as coordinator to upload leave forms.", "warning")
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


@leave_adjustments_bp.route("/upload", methods=["GET", "POST"])
@_require_coordinator
def upload_leave_form():
    db = _get_db()

    if request.method == "POST":
        uploaded = request.files.get("file")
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
        safe_name = (
            secure_filename(original_name)
            or f"leave_form{os.path.splitext(original_name)[1].lower()}"
        )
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
    adjustments = list_leave_adjustments(db, leave_date=filter_date)
    return render_template(
        "leave_adjustment_upload.html",
        adjustments=adjustments,
        filter_date=filter_date or "",
    )