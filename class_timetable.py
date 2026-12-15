import os
import re
import openpyxl
import psycopg2
from psycopg2.extras import Json, RealDictCursor
from werkzeug.utils import secure_filename
from flask import Blueprint, jsonify, render_template, request, session, url_for

class_timetable_bp = Blueprint("class_timetable", __name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_EXTENSIONS = {"xlsx"}

SUBJECT_LTP_RE = re.compile(r"^(.*?)\s*\((\d+)\s*-\s*(\d+)\s*-\s*(\d+)\)$")
FACULTY_DAY_RE = re.compile(r"\(([A-Za-z]+)\)\s*$")
FACULTY_ID_RE = re.compile(r"^(\d+)\s*-\s*(.+)$")
DEFAULT_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def _get_db_connection():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg2.connect(db_url, cursor_factory=RealDictCursor)


def _ensure_table(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS class_timetables (
                sheet_name TEXT PRIMARY KEY,
                sheet_order INTEGER NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
    conn.commit()


def _is_coordinator() -> bool:
    return session.get("coordinator_logged_in") is True


def _allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _clean_text(value) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).strip()


def is_class_sheet(ws) -> bool:
    """
    Identifies class timetable sheets by checking for 'Room No' in cell A9
    (Section 2 header), distinguishing them from the master faculty sheet.
    """
    if ws.max_row is None or ws.max_row < 10:
        return False
    a1 = _clean_text(ws.cell(row=1, column=1).value).lower()
    a9 = _clean_text(ws.cell(row=9, column=1).value).lower()
    b9 = _clean_text(ws.cell(row=9, column=2).value)

    has_room_header = (
        a9 in {"room", "room no", "room no.", "room number"}
        or a9.startswith("room ")
    )
    has_day_time = "day" in a1 and "time" in a1
    return has_room_header and (has_day_time or bool(b9))


def extract_faculty_only_workbook(src_path: str, dst_path: str) -> list:
    """
    Removes all class timetable sheets from a copy of the workbook and saves
    only the remaining faculty sheet(s) to `dst_path` for `process_excel`.
    Returns the list of preserved faculty sheet names.
    """
    wb = openpyxl.load_workbook(src_path)
    class_names = [name for name in wb.sheetnames if is_class_sheet(wb[name])]
    faculty_names = [name for name in wb.sheetnames if name not in class_names]

    if not faculty_names:
        return []

    for name in class_names:
        del wb[name]

    wb.save(dst_path)
    return faculty_names


def _build_merge_lookup(ws):
    """
    Maps top-left coordinates (row, col) -> {"colspan": int, "rowspan": int}
    and records all non-top-left coordinates covered by a merge in `covered`.
    """
    top_left_merges = {}
    covered = set()

    for merge_range in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merge_range.bounds
        colspan = max_col - min_col + 1
        rowspan = max_row - min_row + 1
        top_left_merges[(min_row, min_col)] = {
            "colspan": colspan,
            "rowspan": rowspan,
        }
        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                if (r, c) != (min_row, min_col):
                    covered.add((r, c))

    return top_left_merges, covered


def _is_yellow_fill(cell) -> bool:
    fill = getattr(cell, "fill", None)
    if not fill or fill.fill_type in (None, "none"):
        return False
    fg = getattr(fill, "fgColor", None)
    if not fg:
        return False
    if fg.type == "rgb" and fg.rgb:
        rgb = fg.rgb.upper()[-6:]
        return rgb in {
            "FFFF00",
            "FFF2CC",
            "FFE699",
            "FFEB9C",
            "FFF9C4",
            "FEF08A",
            "FFFF99",
            "FFFFCC",
        }
    return False


def _parse_faculty_cell(raw_text: str, is_secondary: bool):
    cleaned = _clean_text(raw_text)
    if not cleaned:
        return []

    entries = []
    for chunk in cleaned.split("/"):
        part = _clean_text(chunk)
        if not part:
            continue

        day = None
        day_match = FACULTY_DAY_RE.search(part)
        if day_match:
            day = day_match.group(1).strip()
            part = part[: day_match.start()].strip()

        fac_id = None
        fac_name = part
        id_match = FACULTY_ID_RE.match(part)
        if id_match:
            fac_id = id_match.group(1).strip()
            fac_name = id_match.group(2).strip()

        if fac_name:
            entries.append(
                {
                    "id": fac_id,
                    "name": fac_name,
                    "day": day,
                    "secondary": is_secondary,
                }
            )
    return entries


def parse_sheet(ws) -> dict:
    if ws.max_row is None or ws.max_row < 7 or ws.max_column is None or ws.max_column < 2:
        raise ValueError("Sheet is empty or has too few rows/columns.")

    top_left_merges, covered = _build_merge_lookup(ws)

    # 1. Period headers (B1:I1 -> columns 2..9)
    periods = []
    for idx, col in enumerate(range(2, 10), start=1):
        val = _clean_text(ws.cell(row=1, column=col).value)
        periods.append(val if val else f"Period {idx}")

    # 2. Timetable rows (rows 2..7, columns B..I)
    timetable = []
    non_empty_slots = 0

    for row_offset, row in enumerate(range(2, 8)):
        day_label = _clean_text(ws.cell(row=row, column=1).value)
        if not day_label:
            day_label = DEFAULT_DAYS[row_offset]

        slots = []
        col = 2
        while col <= 9:
            if (row, col) in covered:
                col += 1
                continue

            merge_meta = top_left_merges.get((row, col))
            raw_colspan = merge_meta["colspan"] if merge_meta else 1
            colspan = min(raw_colspan, 10 - col)

            subject = _clean_text(ws.cell(row=row, column=col).value)
            if subject:
                non_empty_slots += 1

            upper_subj = subject.upper()
            is_break = upper_subj == "LUNCH" or "LUNCH" in upper_subj
            is_lab = upper_subj.endswith("LAB")

            base_subject = (
                re.sub(r"\s+LAB$", "", subject, flags=re.IGNORECASE).strip()
                if is_lab
                else subject
            )

            slots.append(
                {
                    "subject": subject,
                    "base_subject": base_subject,
                    "colspan": colspan,
                    "is_lab": is_lab,
                    "is_break": is_break,
                }
            )
            col += colspan

        total_span = sum(s["colspan"] for s in slots)
        while total_span < 8:
            slots.append(
                {
                    "subject": "",
                    "base_subject": "",
                    "colspan": 1,
                    "is_lab": False,
                    "is_break": False,
                }
            )
            total_span += 1

        timetable.append({"day": day_label, "slots": slots})

    # 3. Subjects header (row 9, from column B until first empty cell)
    subjects = []
    subject_cols = []
    col = 2
    max_scan_col = max(ws.max_column, 20)
    while col <= max_scan_col:
        raw_label = _clean_text(ws.cell(row=9, column=col).value)
        if not raw_label:
            break

        ltp_match = SUBJECT_LTP_RE.match(raw_label)
        if ltp_match:
            subj_name = ltp_match.group(1).strip()
            l_hrs = int(ltp_match.group(2))
            t_hrs = int(ltp_match.group(3))
            p_hrs = int(ltp_match.group(4))
        else:
            subj_name = raw_label
            l_hrs = None
            t_hrs = None
            p_hrs = None

        subjects.append(
            {
                "name": subj_name,
                "l": l_hrs,
                "t": t_hrs,
                "p": p_hrs,
                "label": raw_label,
            }
        )
        subject_cols.append((col, subj_name))
        col += 1

    if non_empty_slots == 0 and not subjects:
        raise ValueError("Blank or unrecognized sheet structure.")

    # 4. Rooms & Faculty pairs (starting at row 10, stepping by 2 rows)
    rooms = []
    row = 10
    while row <= ws.max_row:
        room_label = _clean_text(ws.cell(row=row, column=1).value)
        first_subj_cell = _clean_text(ws.cell(row=row, column=2).value)

        if not room_label and not first_subj_cell:
            break

        faculty_map = {}
        for subj_col, subj_name in subject_cols:
            fac_list = []

            primary_cell = ws.cell(row=row, column=subj_col)
            fac_list.extend(_parse_faculty_cell(primary_cell.value, is_secondary=False))

            if row + 1 <= ws.max_row:
                secondary_cell = ws.cell(row=row + 1, column=subj_col)
                is_sec = True or _is_yellow_fill(secondary_cell)
                fac_list.extend(_parse_faculty_cell(secondary_cell.value, is_secondary=is_sec))

            if fac_list:
                faculty_map[subj_name] = fac_list

        rooms.append(
            {
                "room": room_label or "Unassigned Room",
                "faculty": faculty_map,
            }
        )
        row += 2

    return {
        "sheet_name": _clean_text(ws.title),
        "periods": periods,
        "timetable": timetable,
        "subjects": subjects,
        "rooms": rooms,
    }


def parse_workbook(file_source) -> dict:
    """
    Parses all class timetable sheets in an .xlsx workbook.
    Non-class sheets (such as the +1 master faculty sheet) are skipped silently.
    """
    wb = openpyxl.load_workbook(file_source, data_only=True)
    valid_sheets = []
    warnings = []
    skipped_non_class = []

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        if not is_class_sheet(ws):
            skipped_non_class.append(sheet_name)
            continue

        try:
            parsed = parse_sheet(ws)
            valid_sheets.append(parsed)
        except Exception as exc:
            warnings.append({"sheet_name": sheet_name, "error": str(exc)})

    return {
        "valid_sheets": valid_sheets,
        "warnings": warnings,
        "skipped_non_class": skipped_non_class,
    }


def save_parsed_sheets(valid_sheets: list):
    conn = _get_db_connection()
    try:
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM class_timetables;")
            for idx, sheet_data in enumerate(valid_sheets):
                cur.execute(
                    """
                    INSERT INTO class_timetables (sheet_name, sheet_order, payload, updated_at)
                    VALUES (%s, %s, %s, CURRENT_TIMESTAMP);
                    """,
                    (sheet_data["sheet_name"], idx, Json(sheet_data)),
                )
        conn.commit()
    finally:
        conn.close()


def import_class_workbook(file_storage) -> dict:
    parsed_result = parse_workbook(file_storage.stream)
    valid_sheets = parsed_result["valid_sheets"]
    if not valid_sheets:
        raise ValueError("No valid class timetable sheets were found in the uploaded workbook.")

    save_parsed_sheets(valid_sheets)
    return {
        "sheets": [s["sheet_name"] for s in valid_sheets],
        "warnings": parsed_result["warnings"],
        "skipped_non_class": parsed_result["skipped_non_class"],
    }


def import_class_workbook_from_path(filepath: str) -> dict:
    """
    Parses and saves class timetable sheets from a saved `.xlsx` path if any exist.
    Returns empty `sheets` list when the workbook contains only faculty data.
    """
    parsed_result = parse_workbook(filepath)
    valid_sheets = parsed_result["valid_sheets"]
    if valid_sheets:
        save_parsed_sheets(valid_sheets)

    return {
        "sheets": [s["sheet_name"] for s in valid_sheets],
        "warnings": parsed_result["warnings"],
        "skipped_non_class": parsed_result["skipped_non_class"],
    }


def get_stored_sheet_names() -> list:
    conn = _get_db_connection()
    try:
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT sheet_name FROM class_timetables ORDER BY sheet_order ASC;")
            rows = cur.fetchall()
        return [r["sheet_name"] for r in rows]
    finally:
        conn.close()


def get_stored_sheet_data(sheet_name: str):
    conn = _get_db_connection()
    try:
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM class_timetables WHERE sheet_name = %s;",
                (sheet_name,),
            )
            row = cur.fetchone()
        return row["payload"] if row else None
    finally:
        conn.close()


@class_timetable_bp.route("/class-timetable", methods=["GET"])
def index():
    sheets = []
    db_error = None
    try:
        sheets = get_stored_sheet_names()
    except Exception as exc:
        db_error = str(exc)

    page_config = {
        "sheets": sheets,
        "isCoordinator": _is_coordinator(),
        "uploadUrl": url_for("class_timetable.upload_workbook"),
        "dataUrlTemplate": url_for("class_timetable.get_sheet_data", sheet_name="__SHEET__"),
        "dbError": db_error,
    }
    return render_template(
        "class_timetable.html",
        sheets=sheets,
        is_coordinator=_is_coordinator(),
        page_config=page_config,
    )


@class_timetable_bp.route("/class-timetable/upload", methods=["POST"])
def upload_workbook():
    if not _is_coordinator():
        return jsonify({"error": "Coordinator login is required to upload workbooks."}), 403

    if "file" not in request.files:
        return jsonify({"error": "No file part found in the request."}), 400

    uploaded = request.files["file"]
    filename = secure_filename(uploaded.filename or "")
    if not filename:
        return jsonify({"error": "Please select an .xlsx workbook to upload."}), 400

    if not _allowed_file(filename):
        return jsonify({"error": "Invalid file type. Only .xlsx Excel workbooks are accepted."}), 400

    uploaded.stream.seek(0, os.SEEK_END)
    file_size = uploaded.stream.tell()
    uploaded.stream.seek(0)
    if file_size == 0:
        return jsonify({"error": "The uploaded Excel file is empty."}), 400
    if file_size > MAX_UPLOAD_BYTES:
        return jsonify({"error": "File exceeds the 10 MB upload limit."}), 400

    try:
        result = import_class_workbook(uploaded)
        return jsonify(
            {
                "message": f"Successfully imported {len(result['sheets'])} class timetable sheet(s).",
                "sheets": result["sheets"],
                "warnings": result["warnings"],
            }
        )
    except ValueError as val_err:
        return jsonify({"error": str(val_err)}), 400
    except Exception as exc:
        return jsonify({"error": f"Failed to parse or store workbook: {exc}"}), 500


@class_timetable_bp.route("/class-timetable/data/<path:sheet_name>", methods=["GET"])
def get_sheet_data(sheet_name: str):
    try:
        payload = get_stored_sheet_data(sheet_name)
    except Exception as exc:
        return jsonify({"error": f"Database error: {exc}"}), 500

    if not payload:
        return jsonify({"error": f"Class sheet '{sheet_name}' was not found."}), 404

    return jsonify(payload)