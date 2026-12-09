from flask import Blueprint, request, jsonify
from datetime import datetime, timedelta
import pandas as pd
import os
from sqlalchemy import text

from mcp_server.auth import require_token
from utils.logger import get_logger
from utils.db_loader import get_engine
from services.jira_service import create_timesheet_issue, add_jira_comment, approve_timesheet_issue

logger = get_logger("mcp_timesheet")

timesheet_bp = Blueprint("timesheet", __name__)

CSV_PATH = "data/timesheet_log.csv"
ENGINE = get_engine()


def get_week_window(date_str: str):
    d = datetime.fromisoformat(date_str).date()
    week_start = d - timedelta(days=d.weekday())
    week_end = week_start + timedelta(days=6)
    return week_start.isoformat(), week_end.isoformat()


def err(message: str, code: int):
    return jsonify({"success": False, "description": message}), code


def _sync_csv():
    df = pd.read_sql("SELECT * FROM timesheet_log", ENGINE)
    os.makedirs("data", exist_ok=True)
    df.to_csv(CSV_PATH, index=False)


@timesheet_bp.route("/submit", methods=["POST"])
def submit_timesheet():
    require_token()

    data = request.json or {}
    emp_id = data.get("emp_id")
    date_str = data.get("date")
    hours = data.get("hours")
    project_id = data.get("project_id")

    if not emp_id:
        return err("Missing required field: emp_id", 400)
    if not date_str:
        return err("Missing required field: date", 400)
    if not hours:
        return err("Missing required field: hours", 400)
    if not project_id:
        return err("Missing required field: project_id", 400)

    try:
        datetime.fromisoformat(date_str)
    except ValueError:
        return err(f"Invalid date format: '{date_str}'. Use YYYY-MM-DD.", 400)

    if not isinstance(hours, (int, float)) or hours <= 0 or hours > 24:
        return err("hours must be a number between 1 and 24.", 400)

    week_start, week_end = get_week_window(date_str)
    created_at = datetime.utcnow().isoformat()
    already_existed = False

    with ENGINE.begin() as conn:
        emp = conn.execute(
            text("SELECT name FROM employees WHERE emp_id = :emp_id"),
            {"emp_id": emp_id},
        ).fetchone()
        if not emp:
            return err(f"Employee '{emp_id}' not found. Please check the employee ID.", 404)

        proj = conn.execute(
            text("SELECT name FROM projects WHERE project_id = :project_id"),
            {"project_id": project_id},
        ).fetchone()
        if not proj:
            return err(f"Project '{project_id}' does not exist.", 404)
        project_name = proj[0]

        alloc = conn.execute(
            text(
                """
                SELECT hours_per_week, overtime_allowed, overtime_hours_per_week
                FROM project_allocations
                WHERE emp_id = :emp_id AND project_id = :project_id
                """
            ),
            {"emp_id": emp_id, "project_id": project_id},
        ).fetchone()
        if not alloc:
            return err(
                f"{emp_id} is not allocated to project '{project_name}' ({project_id}). "
                f"You can only log hours for projects assigned to you.",
                403,
            )

        hours_per_week, overtime_allowed, overtime_hours_per_week = alloc
        overtime_allowed = (overtime_allowed or "NO").strip().upper()
        overtime_hours_per_week = overtime_hours_per_week or 0

        leave_conflict = conn.execute(
            text(
                """
                SELECT start_date, end_date, status
                FROM leave_log
                WHERE emp_id = :emp_id
                  AND status IN ('PENDING_HR', 'APPROVED')
                  AND start_date <= :date_str
                  AND end_date >= :date_str
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"emp_id": emp_id, "date_str": date_str},
        ).fetchone()
        if leave_conflict:
            leave_start, leave_end, leave_status = leave_conflict
            status_message = "approved leave" if leave_status == "APPROVED" else "a pending leave request"
            return err(
                f"You already have {status_message} on {date_str}"
                + (f" ({leave_start} to {leave_end})" if leave_start != leave_end else "")
                + ". Timesheet hours cannot be submitted for that date.",
                400,
            )

        leave_days = conn.execute(
            text(
                """
                SELECT COUNT(*) FROM leave_log
                WHERE emp_id = :emp_id
                  AND status = 'APPROVED'
                  AND start_date <= :week_end
                  AND end_date >= :week_start
                """
            ),
            {"emp_id": emp_id, "week_end": week_end, "week_start": week_start},
        ).scalar() or 0

        working_days = max(1, 5 - int(leave_days))
        daily_limit = round(float(hours_per_week) / working_days, 2)
        overtime_daily_limit = round(float(overtime_hours_per_week) / working_days, 2)

        # ── Overtime split calculation ────────────────────────────────────────
        submitted_overtime = max(0.0, float(hours) - daily_limit)

        if float(hours) > daily_limit:
            if overtime_allowed != "YES":
                return err(
                    f"Cannot log {hours} hours for '{project_name}'. "
                    f"Your daily regular limit is {daily_limit} hrs "
                    f"({hours_per_week} hrs/week ÷ {working_days} working days). "
                    f"Overtime is not allowed for this project.",
                    400,
                )
            if submitted_overtime > overtime_daily_limit:
                return err(
                    f"Cannot log {hours} hours for '{project_name}'. "
                    f"Regular limit: {daily_limit} hrs/day, "
                    f"Overtime limit: {overtime_daily_limit} hrs/day "
                    f"({overtime_hours_per_week} overtime hrs/week ÷ {working_days} working days). "
                    f"Max total per day: {daily_limit + overtime_daily_limit} hrs.",
                    400,
                )

        overtime_hours_logged = round(submitted_overtime, 2)

        # ── Fetch existing record for this exact date (includes status) ───────
        existing = conn.execute(
            text(
                """
                SELECT id, jira_issue_key, status FROM timesheet_log
                WHERE emp_id = :emp_id AND project_id = :project_id AND date = :date_str
                """
            ),
            {"emp_id": emp_id, "project_id": project_id, "date_str": date_str},
        ).fetchone()

        jira_key = None

        if existing:
            existing_id, jira_key, existing_status = existing

            # ── Block modification if already approved ────────────────────────
            if existing_status == "APPROVED":
                return err(
                    f"The timesheet for {date_str} on '{project_name}' has already been "
                    f"approved and cannot be modified.",
                    400,
                )
            # ─────────────────────────────────────────────────────────────────

            already_existed = True

            conn.execute(
                text(
                    """
                    UPDATE timesheet_log
                    SET hours = :hours, overtime_hours = :overtime_hours,
                        updated_at = :updated_at, week_start = :week_start, week_end = :week_end
                    WHERE id = :existing_id
                    """
                ),
                {
                    "hours": hours,
                    "overtime_hours": overtime_hours_logged,
                    "updated_at": created_at,
                    "week_start": week_start,
                    "week_end": week_end,
                    "existing_id": existing_id,
                },
            )
            logger.info(f"Timesheet UPDATED for {emp_id} | {date_str} | {project_id} | {hours}h")

            if jira_key:
                try:
                    add_jira_comment(
                        jira_key,
                        f"Timesheet updated by {emp_id} on {created_at[:10]}.\n"
                        f"Date: {date_str} | Hours: {hours} | Project: {project_name}",
                    )
                except Exception:
                    logger.exception(f"Failed to update Jira comment for {jira_key}")

        else:
            # ── New record: always create a fresh Jira ticket for this date ───
            # One ticket per day per project — never reuse from another date
            try:
                jira_resp = create_timesheet_issue(
                    emp_id=emp_id,
                    date=date_str,
                    hours=hours,
                    project=project_name,
                    week_start=week_start,
                    week_end=week_end,
                )
                jira_key = jira_resp.get("key")
                logger.info(f"Jira ticket created: {jira_key} for {emp_id} | {date_str}")
            except Exception:
                logger.exception("Failed to create Jira ticket - continuing")

            conn.execute(
                text(
                    """
                    INSERT INTO timesheet_log (
                        emp_id, project_id, date, hours, overtime_hours,
                        week_start, week_end, status, jira_issue_key,
                        created_at, updated_at
                    )
                    VALUES (
                        :emp_id, :project_id, :date_str, :hours, :overtime_hours,
                        :week_start, :week_end, :status, :jira_issue_key,
                        :created_at, :updated_at
                    )
                    """
                ),
                {
                    "emp_id": emp_id,
                    "project_id": project_id,
                    "date_str": date_str,
                    "hours": hours,
                    "overtime_hours": overtime_hours_logged,
                    "week_start": week_start,
                    "week_end": week_end,
                    "status": "PENDING_HR",
                    "jira_issue_key": jira_key,
                    "created_at": created_at,
                    "updated_at": created_at,
                },
            )
            logger.info(f"Timesheet INSERTED for {emp_id} | {date_str} | {project_id} | {hours}h")

    _sync_csv()

    regular_hours_logged = round(float(hours) - overtime_hours_logged, 2)
    overtime_note = (
        f" ({regular_hours_logged} regular + {overtime_hours_logged} overtime)"
        if overtime_hours_logged > 0 else ""
    )

    if already_existed:
        message = (
            f"A timesheet for {date_str} on {project_name} already existed - "
            f"it has been updated to {hours} hours{overtime_note}. Jira: {jira_key or 'N/A'}"
        )
    else:
        message = (
            f"Timesheet submitted successfully: {hours} hours{overtime_note} "
            f"on {project_name} for {date_str}. Jira: {jira_key or 'N/A'}"
        )

    return jsonify(
        {
            "success": True,
            "message": message,
            "emp_id": emp_id,
            "project": project_name,
            "date": date_str,
            "hours": hours,
            "regular_hours": regular_hours_logged,
            "overtime_hours": overtime_hours_logged,
            "daily_limit": daily_limit,
            "overtime_daily_limit": overtime_daily_limit,
            "week": f"{week_start} to {week_end}",
            "jira_issue": jira_key or "N/A",
            "already_existed": already_existed,
        }
    )


@timesheet_bp.route("/approve", methods=["POST"])
def approve_timesheet():
    require_token()

    data = request.json or {}
    emp_id    = data.get("emp_id")
    hr_emp_id = data.get("hr_emp_id")
    date_str  = data.get("date")
    jira_key  = data.get("jira_issue_key")

    if not emp_id:
        return err("Missing required field: emp_id", 400)
    if not hr_emp_id:
        return err("Missing required field: hr_emp_id", 400)

    approved_at = datetime.utcnow().isoformat()

    with ENGINE.begin() as conn:

        # Build filter dynamically
        if jira_key:
            where_clause = "AND jira_issue_key = :identifier"
            params = {"emp_id": emp_id, "identifier": jira_key}
            label = f"Jira key '{jira_key}'"
        elif date_str:
            where_clause = "AND date = :identifier"
            params = {"emp_id": emp_id, "identifier": date_str}
            label = f"date '{date_str}'"
        else:
            # No filter — approve ALL pending for this employee
            where_clause = ""
            params = {"emp_id": emp_id}
            label = "all pending entries"

        rows = conn.execute(
            text(f"""
                SELECT id, jira_issue_key, date FROM timesheet_log
                WHERE emp_id = :emp_id
                  AND status = 'PENDING_HR'
                  {where_clause}
            """),
            params,
        ).fetchall()

        if not rows:
            # Check if already approved
            already = conn.execute(
                text(f"""
                    SELECT COUNT(*) FROM timesheet_log
                    WHERE emp_id = :emp_id
                      AND status = 'APPROVED'
                      {where_clause}
                """),
                params,
            ).scalar() or 0

            if already > 0:
                return jsonify({
                    "success": False,
                    "description": f"Timesheet(s) for {emp_id} ({label}) are already approved."
                }), 200

            return err(
                f"No pending timesheets found for {emp_id} ({label}).",
                404,
            )

        ids = [r[0] for r in rows]
        jira_keys = [r[1] for r in rows if r[1]]

        # SQLite-compatible IN clause (no ANY() support in SQLite)
        placeholders = ",".join(f":id_{i}" for i in range(len(ids)))
        id_params = {f"id_{i}": id_val for i, id_val in enumerate(ids)}

        conn.execute(
            text(f"""
                UPDATE timesheet_log
                SET status = 'APPROVED', approved_by = :hr_emp_id, approved_at = :approved_at
                WHERE id IN ({placeholders})
            """),
            {"hr_emp_id": hr_emp_id, "approved_at": approved_at, **id_params},
        )

    for key in jira_keys:
        try:
            approve_timesheet_issue(key)
        except Exception:
            logger.exception(f"Failed to transition Jira issue {key}")

    _sync_csv()
    logger.info(f"Approved {len(rows)} timesheet(s) for {emp_id} by {hr_emp_id}")

    return jsonify({
        "success": True,
        "message": f"Approved {len(rows)} timesheet entry/entries for {emp_id}",
        "approved_by": hr_emp_id,
        "approved_at": approved_at,
        "approved_entries": [
            {"id": r[0], "jira_issue_key": r[1], "date": str(r[2])} for r in rows
        ]
    })