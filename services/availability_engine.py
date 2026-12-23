from datetime import date
from services.adjustment_engine import cleanup_expired_adjustments, get_local_now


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


def get_slot_adjustment_notices(day, period, db_conn, target_date=None, now=None) -> list:
    """
    Return explanatory notices for faculty who would otherwise appear free in (day, period),
    but are currently unavailable because they are adjusting a class for another faculty member.
    """
    current_dt = get_local_now(now)
    cleanup_expired_adjustments(db_conn, now=current_dt)
    eff_date = _normalize_target_date(target_date)

    if eff_date is not None:
        date_filter = "AND a.adjustment_date = %s"
        params = (current_dt, period, eff_date, day, period)
    else:
        date_filter = "AND a.day_of_week = %s"
        params = (current_dt, period, day, day, period)

    query = f"""
        SELECT
            a.faculty_id,
            sub_f.name AS faculty_name,
            a.original_faculty_id,
            orig_f.name AS original_faculty_name,
            a.adjustment_date,
            a.period,
            a.subject_details
        FROM timetable_adjustments a
        JOIN faculty sub_f ON sub_f.id = a.faculty_id
        JOIN faculty orig_f ON orig_f.id = a.original_faculty_id
        WHERE a.expires_at > %s
          AND a.period = %s
          {date_filter}
          AND a.faculty_id NOT IN (
              SELECT faculty_id
              FROM timetable
              WHERE day = %s AND period = %s AND is_occupied = TRUE
          )
        ORDER BY sub_f.name ASC;
    """

    with db_conn.cursor() as cursor:
        cursor.execute(query, params)
        rows = cursor.fetchall()

    notices = []
    for row in rows:
        notices.append(
            {
                "faculty_id": row["faculty_id"],
                "faculty_name": row["faculty_name"],
                "original_faculty_id": row["original_faculty_id"],
                "original_faculty_name": row["original_faculty_name"],
                "adjustment_date": str(row["adjustment_date"]),
                "period": int(row["period"]),
                "subject_details": row["subject_details"],
                "message": (
                    f"{row['faculty_name']} ({row['faculty_id']}) is adjusting a class "
                    f"in this slot for {row['original_faculty_name']} ({row['original_faculty_id']}) "
                    f"on {row['adjustment_date']} ({row['subject_details']})."
                ),
            }
        )
    return notices