import re
import openpyxl
from psycopg2.extras import execute_values

EMAIL_SHEET_NAMES = {
    "emails",
    "faculty emails",
    "email",
    "faculty email",
    "mail ids",
    "faculty mail ids",
}


def _parse_faculty_header(raw_header):
    """Extract Emp ID and Faculty Name from 'Emp ID-Name'."""
    text = str(raw_header).strip()
    if "-" in text:
        emp_id, emp_name = text.split("-", 1)
        return emp_id.strip(), emp_name.strip()
    return text, text


def _normalize_emp_id(raw_val):
    if raw_val is None:
        return ""
    if isinstance(raw_val, float) and raw_val.is_integer():
        return str(int(raw_val)).strip()
    return str(raw_val).strip()


def _build_merge_map(ws):
    """Map every (row, col) in a merged range to its top-left coordinates and column span."""
    merge_map = {}
    for rng in ws.merged_cells.ranges:
        span_cols = rng.max_col - rng.min_col + 1
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                merge_map[(r, c)] = (
                    rng.min_row,
                    rng.min_col,
                    rng.max_row,
                    rng.max_col,
                    span_cols,
                )
    return merge_map


def _get_cell_value(ws, r, c, merge_map):
    """Return cell value, reading from top-left cell if (r, c) is part of a merge."""
    if (r, c) in merge_map:
        min_r, min_c, _, _, _ = merge_map[(r, c)]
        return ws.cell(min_r, min_c).value
    return ws.cell(r, c).value


def _find_emails_sheet(wb):
    for sheet_name in wb.sheetnames:
        if sheet_name.strip().lower() in EMAIL_SHEET_NAMES:
            return wb[sheet_name]
    return None


def _parse_emails_sheet(ws):
    """
    Parse an Emails sheet with columns: Emp ID, Name of the Faculty, Mail ID.
    Supports both explicit header rows and headerless 3-column sheets.
    Returns dict: {emp_id: {"name": str, "email": str}}.
    """
    email_records = {}
    if ws is None:
        return email_records

    id_col, name_col, mail_col = 0, 1, 2
    header_checked = False

    for row in ws.iter_rows(values_only=True):
        if not row or all(cell is None or str(cell).strip() == "" for cell in row):
            continue

        cells = [str(c).strip() if c is not None else "" for c in row]

        if not header_checked:
            header_checked = True
            lowered = [c.lower() for c in cells]
            has_id_hdr = any("id" in c or "emp" in c for c in lowered)
            has_mail_hdr = any("mail" in c for c in lowered)
            if has_id_hdr and has_mail_hdr:
                for idx, col_name in enumerate(lowered):
                    if "mail" in col_name:
                        mail_col = idx
                    elif "name" in col_name:
                        name_col = idx
                    elif "id" in col_name or "emp" in col_name:
                        id_col = idx
                continue

        emp_id = _normalize_emp_id(row[id_col] if id_col < len(row) else None)
        emp_name = str(row[name_col]).strip() if name_col < len(row) and row[name_col] is not None else ""
        raw_mail = str(row[mail_col]).strip().lower() if mail_col < len(row) and row[mail_col] is not None else ""

        if not emp_id or not raw_mail:
            continue
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_mail):
            continue

        email_records[emp_id] = {
            "name": emp_name,
            "email": raw_mail,
        }

    return email_records


def process_excel(filepath, db_conn):
    try:
        wb = openpyxl.load_workbook(filepath, data_only=True)
        has_faculty_sheet = "Faculty Timetables" in wb.sheetnames
        emails_ws = _find_emails_sheet(wb)
        parsed_emails = _parse_emails_sheet(emails_ws)

        if not has_faculty_sheet and not parsed_emails:
            return (
                False,
                "Import failed: Sheet 'Faculty Timetables' or 'Emails' not found.",
            )

        # Standalone Emails-only workbook import: only update faculty already in DB
        if not has_faculty_sheet and parsed_emails:
            updated_count = 0
            with db_conn.cursor() as cursor:
                for emp_id, info in parsed_emails.items():
                    cursor.execute(
                        """
                        UPDATE faculty
                        SET email = %s
                        WHERE id = %s;
                        """,
                        (info["email"], emp_id),
                    )
                    updated_count += cursor.rowcount
            db_conn.commit()
            skipped_count = len(parsed_emails) - updated_count
            skipped_note = (
                f" ({skipped_count} unmatched email ID(s) skipped)"
                if skipped_count > 0
                else ""
            )
            return (
                True,
                f"Success: Updated {updated_count} faculty email record(s) in Neon PostgreSQL{skipped_note}.",
            )

        ws = wb["Faculty Timetables"]
        merge_map = _build_merge_map(ws)

        day_map = {
            "Mon": "Monday", "Monday": "Monday",
            "Tue": "Tuesday", "Tuesday": "Tuesday",
            "Wed": "Wednesday", "Wednesday": "Wednesday",
            "Thu": "Thursday", "Thursday": "Thursday",
            "Fri": "Friday", "Friday": "Friday",
            "Sat": "Saturday", "Saturday": "Saturday",
        }

        col_to_period = {2: 1, 3: 2, 4: 3, 5: 4, 6: 5, 7: 6, 8: 7, 9: 8}

        faculty_records = {}
        timetable_records = []

        max_row = ws.max_row
        row_idx = 1

        while row_idx <= max_row:
            cell_a = ws.cell(row_idx, 1).value
            if cell_a is None or str(cell_a).strip() == "":
                row_idx += 1
                continue

            next_cell_a = (
                str(ws.cell(row_idx + 1, 1).value).strip()
                if (row_idx + 1 <= max_row and ws.cell(row_idx + 1, 1).value is not None)
                else ""
            )

            if "day" in next_cell_a.lower():
                emp_id, emp_name = _parse_faculty_header(cell_a)
                if emp_id:
                    faculty_records[emp_id] = emp_name

                for day_offset in range(2, 8):
                    r_pos = row_idx + day_offset
                    if r_pos > max_row:
                        break

                    raw_day = ws.cell(r_pos, 1).value
                    if raw_day is None:
                        continue

                    day_key = str(raw_day).strip()
                    if day_key not in day_map:
                        continue

                    norm_day = day_map[day_key]
                    processed_in_row = set()

                    for col_idx in range(2, 10):
                        if col_idx in processed_in_row:
                            continue

                        val = _get_cell_value(ws, r_pos, col_idx, merge_map)
                        if val is None:
                            continue

                        val_str = str(val).strip()
                        if val_str == "" or val_str.upper() == "LUNCH":
                            continue

                        if (r_pos, col_idx) in merge_map:
                            _, min_c, _, max_c, _ = merge_map[(r_pos, col_idx)]
                            covered_cols = list(range(min_c, max_c + 1))
                        else:
                            covered_cols = [col_idx]

                        for c_item in covered_cols:
                            processed_in_row.add(c_item)
                            if c_item in col_to_period:
                                period_num = col_to_period[c_item]
                                timetable_records.append(
                                    (emp_id, norm_day, period_num, val_str, True)
                                )

                row_idx += 9
            else:
                row_idx += 1

        with db_conn.cursor() as cursor:
            # Preserve previously stored emails if the current workbook lacks an Emails sheet
            cursor.execute(
                "SELECT id, email FROM faculty WHERE email IS NOT NULL AND TRIM(email) <> '';"
            )
            existing_emails = {row["id"]: row["email"] for row in cursor.fetchall()}

            merged_emails = {
                fid: email
                for fid, email in existing_emails.items()
                if fid in faculty_records
            }
            matched_email_count = 0
            for emp_id, info in parsed_emails.items():
                if emp_id in faculty_records:
                    merged_emails[emp_id] = info["email"]
                    matched_email_count += 1

            faculty_rows = []
            for fid, fname in faculty_records.items():
                workload = sum(
                    1 for rec in timetable_records if rec[0] == fid and rec[4] is True
                )
                faculty_rows.append((fid, fname, workload, merged_emails.get(fid)))

            cursor.execute("DELETE FROM timetable;")
            cursor.execute("DELETE FROM faculty;")

            if faculty_rows:
                execute_values(
                    cursor,
                    "INSERT INTO faculty (id, name, weekly_workload, email) VALUES %s",
                    faculty_rows,
                )

            if timetable_records:
                execute_values(
                    cursor,
                    """INSERT INTO timetable
                       (faculty_id, day, period, subject_details, is_occupied)
                       VALUES %s""",
                    timetable_records,
                )

        db_conn.commit()
        unmatched_emails = len(parsed_emails) - matched_email_count
        email_note = (
            f" and {matched_email_count} email mapping(s)"
            + (f" ({unmatched_emails} unmatched email row(s) ignored)" if unmatched_emails > 0 else "")
            if parsed_emails
            else ""
        )
        return (
            True,
            f"Success: Imported {len(faculty_records)} faculty members, "
            f"{len(timetable_records)} class periods{email_note} into Neon PostgreSQL.",
        )
    except Exception as e:
        db_conn.rollback()
        return False, f"Import failed: {str(e)}"