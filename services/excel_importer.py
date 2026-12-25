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


def _normalize_phone(raw_val):
    """Normalize Excel numeric or text phone values into a clean string."""
    if raw_val is None or isinstance(raw_val, bool):
        return ""
    if isinstance(raw_val, int):
        return str(raw_val).strip()
    if isinstance(raw_val, float):
        if raw_val.is_integer():
            return str(int(raw_val)).strip()
        return str(raw_val).strip()
    text = str(raw_val).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if text.lower() in {"", "none", "nan", "n/a", "na", "-"}:
        return ""
    return text


def _is_phone_header(col_name: str) -> bool:
    return bool(
        re.search(r"\b(ph|ph\.?\s*no|phone|mobile|mob|contact|cell|tel)\b", col_name)
    ) or "phone" in col_name or "mobile" in col_name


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
    Parse an Emails sheet with columns: Emp ID, Name, Mail ID, Ph No.
    Supports both explicit header rows (3 or 4 columns) and headerless sheets.
    Returns dict: {emp_id: {"name": str, "email": str | None, "phone": str | None}}.
    """
    contact_records = {}
    if ws is None:
        return contact_records

    id_col, name_col, mail_col, phone_col = 0, 1, 2, 3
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
            has_phone_hdr = any(_is_phone_header(c) for c in lowered)
            if has_id_hdr and (has_mail_hdr or has_phone_hdr):
                mail_col = None
                phone_col = None
                for idx, col_name in enumerate(lowered):
                    if "mail" in col_name:
                        mail_col = idx
                    elif _is_phone_header(col_name):
                        phone_col = idx
                    elif "name" in col_name:
                        name_col = idx
                    elif "id" in col_name or "emp" in col_name:
                        id_col = idx
                continue

        emp_id = _normalize_emp_id(
            row[id_col] if id_col is not None and id_col < len(row) else None
        )
        emp_name = (
            str(row[name_col]).strip()
            if name_col is not None and name_col < len(row) and row[name_col] is not None
            else ""
        )
        raw_mail = (
            str(row[mail_col]).strip().lower()
            if mail_col is not None and mail_col < len(row) and row[mail_col] is not None
            else ""
        )
        raw_phone = (
            _normalize_phone(row[phone_col])
            if phone_col is not None and phone_col < len(row)
            else ""
        )

        valid_mail = (
            raw_mail if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_mail) else None
        )
        valid_phone = raw_phone or None

        if not emp_id or (not valid_mail and not valid_phone):
            continue

        contact_records[emp_id] = {
            "name": emp_name,
            "email": valid_mail,
            "phone": valid_phone,
        }

    return contact_records


def process_excel(filepath, db_conn):
    try:
        wb = openpyxl.load_workbook(filepath, data_only=True)
        has_faculty_sheet = "Faculty Timetables" in wb.sheetnames
        emails_ws = _find_emails_sheet(wb)
        parsed_contacts = _parse_emails_sheet(emails_ws)

        if not has_faculty_sheet and not parsed_contacts:
            return (
                False,
                "Import failed: Sheet 'Faculty Timetables' or 'Emails' not found.",
            )

        # Standalone Emails-only workbook import: update email & phone for faculty already in DB
        if not has_faculty_sheet and parsed_contacts:
            updated_count = 0
            with db_conn.cursor() as cursor:
                for emp_id, info in parsed_contacts.items():
                    cursor.execute(
                        """
                        UPDATE faculty
                        SET email = COALESCE(%s, email),
                            phone = COALESCE(%s, phone)
                        WHERE id = %s;
                        """,
                        (info["email"], info["phone"], emp_id),
                    )
                    updated_count += cursor.rowcount
            db_conn.commit()
            skipped_count = len(parsed_contacts) - updated_count
            skipped_note = (
                f" ({skipped_count} unmatched ID(s) skipped)"
                if skipped_count > 0
                else ""
            )
            return (
                True,
                f"Success: Updated {updated_count} faculty contact record(s) (email/phone) in Neon PostgreSQL{skipped_note}.",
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
            # Preserve previously stored emails & phones if the workbook lacks an Emails sheet
            cursor.execute(
                """
                SELECT id, email, phone
                FROM faculty
                WHERE (email IS NOT NULL AND TRIM(email) <> '')
                   OR (phone IS NOT NULL AND TRIM(phone) <> '');
                """
            )
            existing_emails = {}
            existing_phones = {}
            for row in cursor.fetchall():
                if row.get("email") and str(row["email"]).strip():
                    existing_emails[row["id"]] = row["email"]
                if row.get("phone") and str(row["phone"]).strip():
                    existing_phones[row["id"]] = row["phone"]

            merged_emails = {
                fid: email
                for fid, email in existing_emails.items()
                if fid in faculty_records
            }
            merged_phones = {
                fid: phone
                for fid, phone in existing_phones.items()
                if fid in faculty_records
            }

            matched_contact_count = 0
            for emp_id, info in parsed_contacts.items():
                if emp_id in faculty_records:
                    if info["email"]:
                        merged_emails[emp_id] = info["email"]
                    if info["phone"]:
                        merged_phones[emp_id] = info["phone"]
                    matched_contact_count += 1

            faculty_rows = []
            for fid, fname in faculty_records.items():
                workload = sum(
                    1 for rec in timetable_records if rec[0] == fid and rec[4] is True
                )
                faculty_rows.append(
                    (fid, fname, workload, merged_emails.get(fid), merged_phones.get(fid))
                )

            cursor.execute("DELETE FROM timetable;")
            cursor.execute("DELETE FROM faculty;")

            if faculty_rows:
                execute_values(
                    cursor,
                    "INSERT INTO faculty (id, name, weekly_workload, email, phone) VALUES %s",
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
        unmatched_contacts = len(parsed_contacts) - matched_contact_count
        contact_note = (
            f" and {matched_contact_count} contact mapping(s)"
            + (
                f" ({unmatched_contacts} unmatched contact row(s) ignored)"
                if unmatched_contacts > 0
                else ""
            )
            if parsed_contacts
            else ""
        )
        return (
            True,
            f"Success: Imported {len(faculty_records)} faculty members, "
            f"{len(timetable_records)} class periods{contact_note} into Neon PostgreSQL.",
        )
    except Exception as e:
        db_conn.rollback()
        return False, f"Import failed: {str(e)}"