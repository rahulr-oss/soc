-- Migration: Create temporary leave_class_adjustments table
-- Stores date-scoped class work adjustments extracted from uploaded leave forms.
-- Never mutates the permanent `timetable` table.

CREATE TABLE IF NOT EXISTS leave_class_adjustments (
    id SERIAL PRIMARY KEY,
    applicant_faculty_id TEXT NOT NULL,
    applicant_name TEXT NOT NULL,
    leave_date DATE NOT NULL,
    period INTEGER NOT NULL CHECK (period BETWEEN 1 AND 8),
    substitute_faculty_id TEXT NOT NULL,
    substitute_name TEXT NOT NULL,
    source_filename TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_leave_adj_applicant_date_period_sub
        UNIQUE (applicant_faculty_id, leave_date, period, substitute_faculty_id)
);

CREATE INDEX IF NOT EXISTS idx_leave_adj_date_period_sub
    ON leave_class_adjustments (leave_date, period, substitute_faculty_id);

CREATE INDEX IF NOT EXISTS idx_leave_adj_date_period_app
    ON leave_class_adjustments (leave_date, period, applicant_faculty_id);