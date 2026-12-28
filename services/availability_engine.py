from datetime import date, datetime
from typing import Optional

from services.leave_adjustment_service import (
    DEFAULT_PERIOD_TIMINGS,
    VALID_PERIODS,
    get_period_end_time,
    is_adjustment_active,
    list_leave_adjustments,
)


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


def _active_periods_for_date(
    eff_date: date,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> list[int]:
    """Return periods (1..8) whose class end time has NOT yet passed on `eff_date`."""
    return [
        p
        for p in sorted(VALID_PERIODS)
        if is_adjustment_active(
            eff_date,
            p,
            reference_dt=reference_dt,
            period_timings=period_timings,
        )
    ]


def search_availability(
    day,
    period,
    db_conn,
    target_date=None,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
):
    """
    Return free faculty for (day, period) [and optional target_date].

    When target_date is provided:
    - Temporary leave adjustments apply ONLY while that period is still active
      (before that period's end time in IST on target_date). Once that class
      time ends, Faculty 2 (the substitute) immediately reverts to free per their
      actual permanent timetable.
    - While active, a faculty member is free ONLY IF their base timetable shows
      them free AND they have no active adjustment for (target_date, period) as
      either a substitute OR the applicant on leave.
    - Daily workload includes active temporary substitute periods on target_date.
    """
    eff_date = _normalize_target_date(target_date)

    if eff_date is not None:
        period_active = is_adjustment_active(
            eff_date,
            int(period),
            reference_dt=reference_dt,
            period_timings=period_timings,
        )
        active_periods = _active_periods_for_date(
            eff_date,
            reference_dt=reference_dt,
            period_timings=period_timings,
        )

        if period_active and active_periods:
            active_placeholders = ", ".join(["%s"] * len(active_periods))
            query = f"""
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
                              AND la_day.period IN ({active_placeholders})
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
                        SELECT substitute_faculty_id
                        FROM leave_class_adjustments
                        WHERE leave_date = %s AND period = %s
                    )
                    AND f.id NOT IN (
                        SELECT applicant_faculty_id
                        FROM leave_class_adjustments
                        WHERE leave_date = %s AND period = %s
                    )
                    AND (
                        (
                            SELECT COUNT(*)
                            FROM timetable
                            WHERE faculty_id = f.id AND day = %s AND is_occupied = TRUE
                        )
                        +
                        (
                            SELECT COUNT(DISTINCT period)
                            FROM leave_class_adjustments
                            WHERE substitute_faculty_id = f.id
                              AND leave_date = %s
                              AND period IN ({active_placeholders})
                        )
                    ) <= 4
                ORDER BY day_workload ASC, f.name ASC;
            """
            params = (
                day,
                eff_date,
                *active_periods,
                day,
                period,
                eff_date,
                period,
                eff_date,
                period,
                day,
                eff_date,
                *active_periods,
            )
            with db_conn.cursor() as cursor:
                cursor.execute(query, params)
                return cursor.fetchall()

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
                WHERE day = %s AND period = %s AND is_occupied = TRUE
            )
            AND (
                SELECT COUNT(*)
                FROM timetable
                WHERE faculty_id = f.id AND day = %s AND is_occupied = TRUE
            ) <= 4
        ORDER BY day_workload ASC, f.name ASC;
    """
    params = (day, day, period, day)
    with db_conn.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()


def get_date_adjustments_summary(
    db_conn,
    target_date,
    period: Optional[int] = None,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> list[dict]:
    """
    Return all temporary class adjustments recorded on `target_date` (optionally
    filtered by `period`) to display at the end of Availability Search results.
    """
    eff_date = _normalize_target_date(target_date)
    if eff_date is None:
        return []

    timings_map = period_timings or DEFAULT_PERIOD_TIMINGS
    rows = list_leave_adjustments(
        db_conn,
        leave_date=eff_date,
        include_expired=True,
        reference_dt=reference_dt,
        period_timings=timings_map,
    )
    if period is not None:
        rows = [r for r in rows if int(r["period"]) == int(period)]

    for row in rows:
        end_t = get_period_end_time(int(row["period"]), period_timings=timings_map)
        row["ends_at"] = end_t.strftime("%H:%M")
        row["status_label"] = (
            "Active (Temporary Adjustment)"
            if row["is_active"]
            else "Completed (Reverted to Actual Timetable)"
        )
    return rows


def check_faculty_availability_on_date(
    faculty_id: str,
    day: str,
    period: int,
    db_conn,
    target_date=None,
    reference_dt: Optional[datetime] = None,
    period_timings: Optional[dict[int, str]] = None,
) -> dict:
    """
    Check a specific faculty member's availability for (day, period, target_date),
    accounting for both their base timetable and any active temporary adjustment.
    """
    fid = str(faculty_id).strip()
    eff_date = _normalize_target_date(target_date)
    timings_map = period_timings or DEFAULT_PERIOD_TIMINGS

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM timetable
            WHERE CAST(faculty_id AS TEXT) = %s
              AND day = %s
              AND period = %s
              AND is_occupied = TRUE
            LIMIT 1;
            """,
            (fid, day, int(period)),
        )
        base_busy = cursor.fetchone() is not None

    active_adjustments = []
    if eff_date is not None:
        all_for_slot = get_date_adjustments_summary(
            db_conn,
            target_date=eff_date,
            period=int(period),
            reference_dt=reference_dt,
            period_timings=timings_map,
        )
        active_adjustments = [
            adj
            for adj in all_for_slot
            if adj["is_active"]
            and (
                str(adj["substitute_faculty_id"]) == fid
                or str(adj["applicant_faculty_id"]) == fid
            )
        ]

    if active_adjustments:
        adj = active_adjustments[0]
        if str(adj["substitute_faculty_id"]) == fid:
            reason = (
                f"Busy (Temporary Adjustment: covering Period {period} for "
                f"{adj['applicant_name']} ({adj['applicant_faculty_id']}) until {adj['ends_at']})"
            )
        else:
            reason = (
                f"On Leave (Period {period} covered by "
                f"{adj['substitute_name']} ({adj['substitute_faculty_id']}))"
            )
        return {
            "faculty_id": fid,
            "is_free": False,
            "base_free": not base_busy,
            "reason": reason,
            "adjustment": adj,
        }

    return {
        "faculty_id": fid,
        "is_free": not base_busy,
        "base_free": not base_busy,
        "reason": "Busy (Regular Timetable)" if base_busy else "Free",
        "adjustment": None,
    }