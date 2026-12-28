from datetime import date, datetime


def _normalize_target_date(target_date):
    if target_date is None:
        return None
    if isinstance(target_date, datetime):
        return target_date.date()
    if isinstance(target_date, date):
        return target_date
    if isinstance(target_date, str):
        val = target_date.strip()
        return date.fromisoformat(val) if val else None
    return target_date


def search_availability(day, period, db_conn, target_date=None):
    """
    Return free faculty for (day, period) [and optional target_date] with daily workload <= 4.

    When target_date is provided:
    - A faculty member is free ONLY IF their base timetable shows them free AND
      they have no temporary leave adjustment for (target_date, period) as either
      a substitute OR the applicant on leave.
    - Daily workload includes temporary substitute periods assigned on target_date.
    - Adjustments on other dates do not leak into target_date or date-less queries.
    """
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
                        SELECT COUNT(DISTINCT la_day.period)
                        FROM leave_class_adjustments la_day
                        WHERE la_day.substitute_faculty_id = f.id
                          AND la_day.leave_date = %s
                    )
                ) AS day_workload
            FROM faculty f
            WHERE
                f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable
                    WHERE day = %s
                      AND period = %s
                      AND is_occupied = TRUE
                      AND faculty_id IS NOT NULL
                )
                AND f.id NOT IN (
                    SELECT substitute_faculty_id
                    FROM leave_class_adjustments
                    WHERE leave_date = %s
                      AND period = %s
                      AND substitute_faculty_id IS NOT NULL
                )
                AND f.id NOT IN (
                    SELECT applicant_faculty_id
                    FROM leave_class_adjustments
                    WHERE leave_date = %s
                      AND period = %s
                      AND applicant_faculty_id IS NOT NULL
                )
                AND (
                    (
                        SELECT COUNT(*)
                        FROM timetable
                        WHERE faculty_id = f.id
                          AND day = %s
                          AND is_occupied = TRUE
                    )
                    +
                    (
                        SELECT COUNT(DISTINCT period)
                        FROM leave_class_adjustments
                        WHERE substitute_faculty_id = f.id
                          AND leave_date = %s
                    )
                ) <= 4
            ORDER BY day_workload ASC, f.name ASC;
        """
        params = (
            day, eff_date,
            day, period,
            eff_date, period,
            eff_date, period,
            day, eff_date,
        )
    else:
        query = """
            SELECT
                f.id,
                f.name,
                f.email,
                f.phone,
                (
                    SELECT COUNT(*)
                    FROM timetable t_day
                    WHERE t_day.faculty_id = f.id
                      AND t_day.day = %s
                      AND t_day.is_occupied = TRUE
                ) AS day_workload
            FROM faculty f
            WHERE
                f.id NOT IN (
                    SELECT faculty_id
                    FROM timetable
                    WHERE day = %s
                      AND period = %s
                      AND is_occupied = TRUE
                      AND faculty_id IS NOT NULL
                )
                AND (
                    SELECT COUNT(*)
                    FROM timetable
                    WHERE faculty_id = f.id
                      AND day = %s
                      AND is_occupied = TRUE
                ) <= 4
            ORDER BY day_workload ASC, f.name ASC;
        """
        params = (day, day, period, day)

    with db_conn.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()