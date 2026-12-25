import os
import tempfile
from functools import wraps

import psycopg2
from dotenv import load_dotenv
from flask import (
    Flask, flash, g, redirect, render_template,
    request, session, url_for
)
from psycopg2.extras import RealDictCursor
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from class_adjustment import class_adjustment_bp
from class_timetable import (
    class_timetable_bp,
    extract_faculty_only_workbook,
    import_class_workbook_from_path,
    is_email_sheet,
)
from services.adjustment_engine import (
    cleanup_expired_adjustments,
    ensure_adjustment_schema,
    expire_stale_requests,
    get_active_adjustments_for_faculty,
)
from services.availability_engine import (
    get_slot_adjustment_notices,
    search_availability,
)
from services.excel_importer import process_excel
from services.room_engine import get_room_availability

# Load .env.local first, then .env / Render environment variables
load_dotenv(".env.local")
load_dotenv()

app = Flask(__name__)

DATABASE_URL = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("POSTGRES_URL")
    or os.environ.get("NEON_DATABASE_URL")
)

if not DATABASE_URL:
    raise RuntimeError(
        "Missing DATABASE_URL in environment or .env.local"
    )

app.secret_key = os.environ.get("FLASK_SECRET_KEY")

if not app.secret_key:
    raise RuntimeError(
        "Missing FLASK_SECRET_KEY in environment or .env.local"
    )

COORDINATOR_USERNAME = os.environ.get("COORDINATOR_USERNAME")
COORDINATOR_PASSWORD = os.environ.get("COORDINATOR_PASSWORD")

if not COORDINATOR_USERNAME or not COORDINATOR_PASSWORD:
    raise RuntimeError(
        "Missing COORDINATOR_USERNAME or COORDINATOR_PASSWORD "
        "in environment or .env.local"
    )

COORDINATOR_PASSWORD_HASH = generate_password_hash(
    COORDINATOR_PASSWORD
)

UPLOAD_DIR = os.environ.get(
    "UPLOAD_DIR",
    os.path.join(tempfile.gettempdir(), "cse_timetable_uploads")
)


PERIOD_TIMINGS = {
    1: "09:30 - 10:20",
    2: "10:20 - 11:10",
    3: "11:20 - 12:10",
    4: "12:10 - 01:10 (Lunch)",
    5: "01:10 - 02:00",
    6: "02:00 - 02:50",
    7: "03:00 - 03:50",
    8: "03:50 - 04:30",
}

app.config["PERIOD_TIMINGS"] = PERIOD_TIMINGS
app.config["APP_BASE_URL"] = os.environ.get("APP_BASE_URL", "")
app.config["BREVO_API_KEY"] = os.environ.get("BREVO_API_KEY", "")
app.config["MAIL_FROM_EMAIL"] = os.environ.get("MAIL_FROM_EMAIL", "")
app.config["MAIL_FROM_NAME"] = os.environ.get(
    "MAIL_FROM_NAME", "CSE Timetable Coordinator"
)


# --------------------------------------------------
# DATABASE CONNECTION
# --------------------------------------------------

def get_db():
    db = getattr(g, "_database", None)

    if db is None:
        db = g._database = psycopg2.connect(
            DATABASE_URL,
            cursor_factory=RealDictCursor
        )

    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)

    if db is not None:
        db.close()


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

def init_db():
    db = get_db()

    with db.cursor() as cursor:
        cursor.execute("SET lock_timeout = '5s';")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS faculty (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                weekly_workload INTEGER DEFAULT 0,
                email TEXT,
                phone TEXT
            );
        """)

        cursor.execute("""
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'faculty'
              AND column_name = 'email';
        """)
        if not cursor.fetchone():
            cursor.execute(
                "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS email TEXT;"
            )

        cursor.execute("""
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'faculty'
              AND column_name = 'phone';
        """)
        if not cursor.fetchone():
            cursor.execute(
                "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS phone TEXT;"
            )

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS timetable (
                id SERIAL PRIMARY KEY,
                faculty_id TEXT NOT NULL
                    REFERENCES faculty(id) ON DELETE CASCADE,
                day TEXT NOT NULL,
                period INTEGER NOT NULL,
                subject_details TEXT DEFAULT '',
                is_occupied BOOLEAN DEFAULT FALSE
            );
        """)

    db.commit()
    ensure_adjustment_schema(db)


with app.app_context():
    init_db()


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def is_coordinator_logged_in():
    return session.get("coordinator_logged_in") is True


def require_coordinator(f):

    @wraps(f)
    def decorated_function(*args, **kwargs):

        if not is_coordinator_logged_in():
            flash(
                "Please log in as coordinator to access Import Excel.",
                "warning"
            )

            return redirect(
                url_for("login", next=request.path)
            )

        return f(*args, **kwargs)

    return decorated_function


@app.context_processor
def inject_auth_context():

    logged_in = is_coordinator_logged_in()
    pending_count = 0

    if logged_in:
        db = get_db()
        expire_stale_requests(db)

        with db.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS cnt FROM class_adjustment_requests "
                "WHERE status = 'FACULTY_ACCEPTED';"
            )
            pending_count = cursor.fetchone()["cnt"]

    return {
        "show_import_module": logged_in,
        "coordinator_logged_in": logged_in,
        "coordinator_user": session.get("coordinator_user", ""),
        "period_timings": PERIOD_TIMINGS,
        "pending_coordinator_adjustments": pending_count,
    }


# --------------------------------------------------
# LOGIN
# --------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():

    if is_coordinator_logged_in():
        return redirect(url_for("import_excel"))

    next_url = (
        request.args.get("next")
        or request.form.get("next")
        or url_for("import_excel")
    )

    if not next_url.startswith("/"):
        next_url = url_for("import_excel")

    if request.method == "POST":

        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if (
            username == COORDINATOR_USERNAME
            and check_password_hash(
                COORDINATOR_PASSWORD_HASH,
                password
            )
        ):

            session["coordinator_logged_in"] = True
            session["coordinator_user"] = username

            flash(
                "Coordinator login successful.",
                "success"
            )

            return redirect(next_url)

        flash(
            "Invalid coordinator credentials.",
            "danger"
        )

    return render_template(
        "login.html",
        next_url=next_url
    )


# --------------------------------------------------
# LOGOUT
# --------------------------------------------------

@app.route("/logout")
def logout():

    session.pop("coordinator_logged_in", None)
    session.pop("coordinator_user", None)

    flash(
        "Logged out from coordinator session.",
        "info"
    )

    return redirect(url_for("search"))


# --------------------------------------------------
# HOME PAGE
# --------------------------------------------------

@app.route("/")
@app.route("/home")
def home():
    return render_template("home.html")


# --------------------------------------------------
# DASHBOARD REDIRECT
# --------------------------------------------------

@app.route("/dashboard")
def dashboard():
    return redirect(url_for("home"))


# --------------------------------------------------
# IMPORT EXCEL (Supports Combined & Single-Sheet Workbooks)
# --------------------------------------------------

@app.route("/import", methods=["GET", "POST"])
@require_coordinator
def import_excel():

    if request.method == "POST":

        file = request.files.get("file")

        if file and file.filename.endswith((".xls", ".xlsx")):

            os.makedirs(UPLOAD_DIR, exist_ok=True)

            safe_name = (
                secure_filename(file.filename)
                or "timetable.xlsx"
            )

            filepath = os.path.join(
                UPLOAD_DIR,
                safe_name
            )
            faculty_only_path = os.path.join(
                UPLOAD_DIR,
                f"faculty_{safe_name}"
            )

            file.save(filepath)

            try:
                messages = []
                overall_success = True

                if safe_name.lower().endswith(".xlsx"):
                    # 1. Import 'Faculty Timetables' and/or email sheets (if present)
                    faculty_sheets = extract_faculty_only_workbook(
                        filepath,
                        faculty_only_path
                    )
                    if faculty_sheets:
                        fac_success, fac_msg = process_excel(
                            faculty_only_path,
                            get_db()
                        )
                        overall_success = overall_success and fac_success
                        messages.append(fac_msg)

                    # 2. Upsert any class timetable sheets matched by sheet_name (if present)
                    class_result = import_class_workbook_from_path(filepath)
                    if class_result["sheets"]:
                        messages.append(
                            f"Updated {len(class_result['sheets'])} class timetable sheet(s): "
                            f"{', '.join(class_result['sheets'])}."
                        )

                    # Email sheets are handled above, so don't report them as ignored
                    ignored = [
                        name
                        for name in class_result.get("ignored_sheets", [])
                        if not is_email_sheet(name)
                    ]
                    if ignored:
                        messages.append(
                            f"Ignored {len(ignored)} unrecognized sheet(s): "
                            f"{', '.join(ignored)}."
                        )

                    if not faculty_sheets and not class_result["sheets"]:
                        overall_success = False
                        messages.append(
                            "No valid 'Faculty Timetables', email or class timetable "
                            "sheets found in workbook."
                        )
                else:
                    # Legacy .xls file: run existing faculty importer directly
                    fac_success, fac_msg = process_excel(
                        filepath,
                        get_db()
                    )
                    overall_success = fac_success
                    messages.append(fac_msg)

            except Exception as exc:
                overall_success = False
                messages = [f"Import failed: {exc}"]

            finally:
                if os.path.exists(filepath):
                    os.remove(filepath)
                if os.path.exists(faculty_only_path):
                    os.remove(faculty_only_path)

            flash(
                " ".join(messages),
                "success" if overall_success else "danger"
            )

            return redirect(url_for("dashboard"))

        flash(
            "Invalid file format. Please upload an .xlsx or .xls file.",
            "warning"
        )

    return render_template("import.html")


# --------------------------------------------------
# FACULTY AVAILABILITY SEARCH
# --------------------------------------------------

@app.route("/search", methods=["GET", "POST"])
def search():

    results = []
    adjusted_notices = []
    req_day = ""
    req_period = ""
    req_date = ""

    if request.method == "POST":

        req_day = request.form.get("day", "")
        req_period = request.form.get("period", "")
        req_date = request.form.get("adjustment_date", "").strip()

        if req_day and req_period:

            db = get_db()

            results = search_availability(
                req_day,
                int(req_period),
                db,
                target_date=req_date or None
            )

            adjusted_notices = get_slot_adjustment_notices(
                req_day,
                int(req_period),
                db,
                target_date=req_date or None
            )

    return render_template(
        "search.html",
        results=results,
        adjusted_notices=adjusted_notices,
        req_day=req_day,
        req_period=req_period,
        req_date=req_date
    )


# --------------------------------------------------
# FACULTY LOCATOR
# --------------------------------------------------

@app.route("/locator", methods=["GET", "POST"])
def locator():

    results = []
    searched = False
    req_day = ""
    req_period = ""
    req_query = ""

    if request.method == "POST":

        searched = True

        req_day = request.form.get("day", "")
        req_period = request.form.get("period", "")
        req_query = request.form.get("query", "").strip()

        if req_day and req_period:

            db = get_db()
            search_term = f"%{req_query}%"

            sql = """
                SELECT
                    f.id,
                    f.name,
                    f.email,
                    f.phone,
                    f.weekly_workload,
                    COALESCE(t.subject_details, 'Free')
                        AS subject_details,
                    COALESCE(t.is_occupied, FALSE)
                        AS is_occupied

                FROM faculty f

                LEFT JOIN timetable t
                    ON f.id = t.faculty_id
                    AND t.day = %s
                    AND t.period = %s

                WHERE
                    f.id ILIKE %s
                    OR f.name ILIKE %s

                ORDER BY f.name ASC;
            """

            with db.cursor() as cursor:

                cursor.execute(
                    sql,
                    (
                        req_day,
                        int(req_period),
                        search_term,
                        search_term
                    )
                )

                results = cursor.fetchall()

    return render_template(
        "locator.html",
        results=results,
        searched=searched,
        req_day=req_day,
        req_period=req_period,
        req_query=req_query
    )


# --------------------------------------------------
# INDIVIDUAL FACULTY TIMETABLE
# --------------------------------------------------

@app.route("/faculty/<faculty_id>")
def view_timetable(faculty_id):

    db = get_db()
    cleanup_expired_adjustments(db)

    with db.cursor() as cursor:

        cursor.execute(
            "SELECT * FROM faculty WHERE id = %s;",
            (faculty_id.strip(),)
        )

        faculty = cursor.fetchone()

        if not faculty:
            return "Faculty not found", 404

        cursor.execute(
            """
            SELECT
                day,
                period,
                subject_details,
                is_occupied

            FROM timetable

            WHERE faculty_id = %s;
            """,
            (faculty["id"],)
        )

        entries = cursor.fetchall()

    days = [
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday"
    ]

    schedule = {
        day: {
            p: "Free"
            for p in range(1, 9)
        }
        for day in days
    }

    for entry in entries:

        d = entry["day"]
        p = entry["period"]

        if (
            d in schedule
            and p in schedule[d]
            and entry["is_occupied"]
        ):
            schedule[d][p] = entry["subject_details"]

    # Overlay active temporary adjustments (removed once class time ends)
    adjustments = get_active_adjustments_for_faculty(faculty["id"], db)

    for adj in adjustments["handed_over"]:

        d = adj["day_of_week"]
        p = int(adj["period"])

        if d in schedule and p in schedule[d]:
            schedule[d][p] = (
                f"Adjusted to {adj['faculty_name']} "
                f"({adj['adjustment_date']}): {adj['subject_details']}"
            )

    for adj in adjustments["taken_over"]:

        d = adj["day_of_week"]
        p = int(adj["period"])

        if d in schedule and p in schedule[d]:
            schedule[d][p] = (
                f"Temporary Class (For {adj['original_faculty_name']} – "
                f"{adj['adjustment_date']}): {adj['subject_details']}"
            )

    for d in days:

        if schedule[d][4] == "Free":
            schedule[d][4] = "Lunch"

    return render_template(
        "timetable.html",
        faculty=faculty,
        schedule=schedule,
        days=days,
        active_adjustments=adjustments
    )


# --------------------------------------------------
# TIMETABLE SEARCH
# --------------------------------------------------

@app.route("/timetable", methods=["GET", "POST"])
def timetable_search():

    results = []
    searched = False
    req_query = ""

    if request.method == "POST":

        searched = True

        req_query = request.form.get(
            "query", ""
        ).strip()

        tokens = req_query.split()

        if tokens:

            db = get_db()

            conditions = []
            params = []

            for token in tokens:

                pattern = f"%{token}%"

                conditions.append(
                    "(id ILIKE %s OR name ILIKE %s)"
                )

                params.extend([
                    pattern,
                    pattern
                ])

            sql = f"""
                SELECT id, name

                FROM faculty

                WHERE {" AND ".join(conditions)}

                ORDER BY name ASC;
            """

            with db.cursor() as cursor:

                cursor.execute(
                    sql,
                    tuple(params)
                )

                results = cursor.fetchall()

    return render_template(
        "timetable_search.html",
        results=results,
        searched=searched,
        req_query=req_query
    )


# --------------------------------------------------
# ROOM AVAILABILITY & CLASSROOM OCCUPANCY
# --------------------------------------------------

@app.route("/room-availability", methods=["GET", "POST"])
def room_availability():

    days = [
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday"
    ]

    if request.method == "POST":
        req_day = request.form.get("day", "Monday")
        req_period = request.form.get("period", "1")
    else:
        req_day = request.args.get("day", "Monday")
        req_period = request.args.get("period", "1")

    if req_day not in days:
        req_day = "Monday"

    try:
        period_num = int(req_period)
        if period_num not in PERIOD_TIMINGS:
            period_num = 1
    except (TypeError, ValueError):
        period_num = 1

    room_data = get_room_availability(
        req_day,
        period_num,
        get_db()
    )

    return render_template(
        "room_availability.html",
        days=days,
        req_day=req_day,
        req_period=period_num,
        room_data=room_data
    )


# --------------------------------------------------
# BLUEPRINTS
# --------------------------------------------------

app.register_blueprint(class_timetable_bp)
app.register_blueprint(class_adjustment_bp)


# --------------------------------------------------
# APPLICATION ENTRY POINT
# --------------------------------------------------

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
