from datetime import date
from services.adjustment_engine import cleanup_expired_adjustments, get_local_now


PERIOD_TIMINGS_MAP = {
    1: "09:30 - 10:20",
    2: "10:20 - 11:10",
    3: "11:20 - 12:10",
    4: "12:10 - 01:10 (Lunch)",
    5: "01:10 - 02:00",
    6: "02:00 - 02:50",
    7: "03:00 - 03:50",
    8: "03:50 - 04:30",
}


def _normalize_target_date(target_date):
    if target_date is None:
        return None
    if isinstance(target_date, str):
        val = target_date.strip()
        return date.fromisoformat(val) if val else None
    return target_date


def search_availability(day, period, db_conn, target_date=None, now=None):
    """
    Return free faculty for (day, period) [and optional target_date].
    Treats active temporary adjustments in `timetable_adjustments` as occupied
    and includes adjusted classes in daily workload calculations.
    """
    current_dt = get_local_now(now)
    cleanup_expired_adjustments(db_conn, now=current_dt)
    eff_date = _normalize_target_date(target_date)

    if eff_date is not None:
        query = """
            SELECT
                f.id,
                f.name,
                f.email,
                f.phone,
                (
                    (
                        SELECT COUNT(*)
                        FROM timetable t_day
                        WHERE t_day.faculty_id = f.id
                          AND t_day.day = %s
                          AND t_day.is_occupied = TRUE
                    )
                    +
                    (
                        SELECT COUNT(*)
                        FROM timetable_adjustments a_day
                        WHERE a_day.faculty_id = f.id
                          AND a_day.adjustment_date = %s
                          AND a_day.expires_at > %s
                    )
                ) AS day_workload
            FROM faculty f
            WHERE
                f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable
                    WHERE day = %s AND period = %s AND is_occupied = TRUE
                )
                AND f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable_adjustments
                    WHERE adjustment_date = %s AND period = %s AND expires_at > %s
                )
                AND (
                    (
                        SELECT COUNT(*)
                        FROM timetable
                        WHERE faculty_id = f.id AND day = %s AND is_occupied = TRUE
                    )
                    +
                    (
                        SELECT COUNT(*)
                        FROM timetable_adjustments
                        WHERE faculty_id = f.id AND adjustment_date = %s AND expires_at > %s
                    )
                ) <= 4
            ORDER BY day_workload ASC, f.name ASC;
        """
        params = (
            day, eff_date, current_dt,
            day, period,
            eff_date, period, current_dt,
            day, eff_date, current_dt,
        )
    else:
        query = """
            SELECT
                f.id,
                f.name,
                f.email,
                f.phone,
                (
                    (
                        SELECT COUNT(*)
                        FROM timetable t_day
                        WHERE t_day.faculty_id = f.id
                          AND t_day.day = %s
                          AND t_day.is_occupied = TRUE
                    )
                    +
                    (
                        SELECT COUNT(*)
                        FROM timetable_adjustments a_day
                        WHERE a_day.faculty_id = f.id
                          AND a_day.day_of_week = %s
                          AND a_day.expires_at > %s
                    )
                ) AS day_workload
            FROM faculty f
            WHERE
                f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable
                    WHERE day = %s AND period = %s AND is_occupied = TRUE
                )
                AND f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable_adjustments
                    WHERE day_of_week = %s AND period = %s AND expires_at > %s
                )
                AND (
                    (
                        SELECT COUNT(*)
                        FROM timetable
                        WHERE faculty_id = f.id AND day = %s AND is_occupied = TRUE
                    )
                    +
                    (
                        SELECT COUNT(*)
                        FROM timetable_adjustments
                        WHERE faculty_id = f.id AND day_of_week = %s AND expires_at > %s
                    )
                ) <= 4
            ORDER BY day_workload ASC, f.name ASC;
        """
        params = (
            day, day, current_dt,
            day, period,
            day, period, current_dt,
            day, day, current_dt,
        )

    with db_conn.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()


def get_slot_adjustment_notices(day: str, period: int, db_conn, target_date=None, now=None) -> list[dict]:
    """
    Return active temporary adjustment notices for the searched day & period
    (optionally filtered by a specific adjustment_date), including explicit slot/timing details.
    """
    period_num = int(period)
    # expires_at is stored in local (APP_TIMEZONE) time, so compare with local time,
    # not the database server's CURRENT_TIMESTAMP.
    current_dt = get_local_now(now)
    cleanup_expired_adjustments(db_conn, now=current_dt)
    eff_date = _normalize_target_date(target_date)

    params = [day, period_num]
    date_filter = ""
    if eff_date is not None:
        date_filter = "AND a.adjustment_date = %s"
        params.append(eff_date)
    params.append(current_dt)

    with db_conn.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT
                a.faculty_id,
                r.request_uuid,
                sub_f.name AS substitute_name,
                a.original_faculty_id,
                orig_f.name AS original_name,
                a.adjustment_date,
                a.day_of_week,
                a.period,
                a.subject_details
            FROM timetable_adjustments a
            JOIN class_adjustment_requests r ON r.id = a.request_id
            JOIN faculty sub_f ON sub_f.id = a.faculty_id
            JOIN faculty orig_f ON orig_f.id = a.original_faculty_id
            WHERE a.day_of_week = %s
              AND a.period = %s
              {date_filter}
              AND a.expires_at > %s
            ORDER BY a.adjustment_date ASC, sub_f.name ASC;
            """,
            tuple(params),
        )
        rows = cursor.fetchall()

    notices = []
    for row in rows:
        item = dict(row)
        p_num = int(item.get("period") or period_num)
        p_time = PERIOD_TIMINGS_MAP.get(p_num, "")
        p_slot = f"Period {p_num} ({p_time})" if p_time else f"Period {p_num}"
        adj_date_str = str(item.get("adjustment_date") or "")
        day_str = item.get("day_of_week") or day

        item["adjustment_date"] = adj_date_str
        item["slot_label"] = p_slot
        item["details"] = (
            f"{item['substitute_name']} ({item['faculty_id']}) is adjusting a class in "
            f"{p_slot} on {adj_date_str} ({day_str}) for "
            f"{item['original_name']} ({item['original_faculty_id']}) "
            f"[{item['subject_details']}]."
        )
        # Previous key names, so existing templates keep working
        item["faculty_name"] = item["substitute_name"]
        item["original_faculty_name"] = item["original_name"]
        item["message"] = item["details"]
        notices.append(item)

    return notices
