# from sqlalchemy import text

# from config.llm_factory import get_llm
# from utils.db_loader import build_db
# from utils.schema_prompt import build_schema_prompt
# from utils.logger import get_logger

# logger = get_logger("text2sql")

# llm = get_llm()
# engine = build_db()


# def text2sql_agent(state):
#     logger.info("Text2SQL agent started")
#     logger.info(f"User query: {state['query']}")

#     schema_prompt = build_schema_prompt()

#     prompt = f"""
# You are an expert Text-to-SQL system.

# Use ONLY the database schema provided below.
# Do NOT invent tables or columns.

# {schema_prompt}

# Rules:
# - Generate only SELECT queries
# - Use exact table and column names
# - No explanations
# - No markdown
# - No comments
# - Queries on leave_log must always be filtered by emp_id
# - Do not return data for other employees

# User question:
# {state['query']}
# """

#     sql = llm.invoke(prompt).content.strip()
#     logger.info(f"Generated SQL: {sql}")

#     if not sql.lower().startswith("select"):
#         logger.warning("Non-SELECT query generated, skipping execution")
#         return {}

#     try:
#         with engine.connect() as conn:
#             rows = conn.execute(text(sql)).fetchall()
#     except Exception:
#         logger.exception("SQL execution failed")
#         raise

#     logger.info(f"Rows returned: {len(rows)}")
#     if rows:
#         logger.info(f"Sample row: {rows[0]}")

#     return {"sql_result": rows}


from sqlalchemy import text

from config.llm_factory import get_llm
from utils.db_loader import build_db
from utils.schema_prompt import build_schema_prompt
from utils.logger import get_logger

logger = get_logger("text2sql")

llm = get_llm()
engine = build_db()


def text2sql_agent(state):
    logger.info("Text2SQL agent started")
    logger.info(f"User query: {state['query']}")

    user = state.get("user", {})
    emp_id = user.get("emp_id")
    role = user.get("role", "employee")

    if not emp_id:
        return {
            "error": {
                "code": "NO_USER_CONTEXT",
                "message": "User identity could not be determined."
            }
        }

    q = state["query"].lower()

    allocation_project_keywords = ["ai automation", "hr portal", "payroll system", "recruitment drive", "p001", "p002", "p003", "p004"]
    allocation_intent_keywords = ["assigned hours", "allocated hours", "hours assigned", "assigned to me", "allocated to me", "overtime hours", "overtime allowed", "assigned and overtime", "allocation for", "breakup"]
    if any(phrase in q for phrase in allocation_intent_keywords) or any(pk in q for pk in allocation_project_keywords):
        project_filters = {
            "ai automation": "AI Automation",
            "hr portal": "HR Portal",
            "payroll system": "Payroll System",
            "recruitment drive": "Recruitment Drive",
            "p001": "P001",
            "p002": "P002",
            "p003": "P003",
            "p004": "P004",
        }

        project_where = ""
        for phrase, value in project_filters.items():
            if phrase in q:
                if value.startswith("P"):
                    project_where = f" AND pa.project_id = '{value}'"
                else:
                    project_where = f" AND LOWER(p.name) = '{value.lower()}'"
                break

        scope_my_allocations = any(phrase in q for phrase in ["my assigned", "my allocated", "assigned to me", "allocated to me", "my overtime", "my projects"])
        emp_where = f"pa.emp_id = '{emp_id}'" if role != 'hr' or scope_my_allocations else "1=1"

        sql = f"""
SELECT
    pa.emp_id AS employee_id,
    e.name AS employee_name,
    p.name AS project,
    pa.hours_per_week,
    ROUND(pa.hours_per_week / 5.0, 2) AS assigned_hours_per_day,
    pa.overtime_allowed,
    pa.overtime_hours_per_week,
    CASE
        WHEN UPPER(COALESCE(pa.overtime_allowed, 'NO')) = 'YES'
            THEN ROUND(COALESCE(pa.overtime_hours_per_week, 0) / 5.0, 2)
        ELSE 0
    END AS overtime_hours_per_day
FROM project_allocations pa
LEFT JOIN employees e ON pa.emp_id = e.emp_id
LEFT JOIN projects p ON pa.project_id = p.project_id
WHERE {emp_where}{project_where}
ORDER BY p.name, pa.emp_id
""".strip()
        logger.info(f"Using deterministic SQL for assigned-hours query: {sql}")
        try:
            with engine.connect() as conn:
                rows = conn.execute(text(sql)).fetchall()
        except Exception:
            logger.exception("SQL execution failed")
            raise

        logger.info(f"Rows returned: {len(rows)}")
        if rows:
            logger.info(f"Sample row: {rows[0]}")
            return {"sql_result": rows}

        if project_where and (role != 'hr' or scope_my_allocations):
            assigned_projects_sql = f"""
SELECT p.name AS project, pa.project_id
FROM project_allocations pa
LEFT JOIN projects p ON pa.project_id = p.project_id
WHERE pa.emp_id = '{emp_id}'
ORDER BY p.name
""".strip()
            with engine.connect() as conn:
                assigned_projects = conn.execute(text(assigned_projects_sql)).fetchall()

            if assigned_projects:
                project_list = ", ".join(
                    f"{row[0]} ({row[1]})" for row in assigned_projects
                )
                return {
                    "action_status": (
                        f"You are not assigned to that project. Your current project allocations are: {project_list}."
                    )
                }

            return {"action_status": "You do not have any project allocations assigned yet."}

        return {"sql_result": rows}

    schema_prompt = build_schema_prompt()

    prompt = f"""
You are an expert Text-to-SQL system.
IMPORTANT: Do NOT query the chat_history table or the timesheets table.
Use ONLY the database schema provided below.
Do NOT invent tables or columns.

{schema_prompt}

User context:
- role = {role}
- emp_id = {emp_id}

Rules:
- Generate ONLY a single SELECT query
- Use exact table and column names from the schema above
- No explanations, no markdown, no comments
- DO NOT concatenate multiple SELECT statements

Access control:
- If role = employee:
    - Restrict ALL results to emp_id = '{emp_id}'
    - Do NOT return data for other employees
    - Applies to: leave_log, timesheet_log, payslips, etc.
- If role = hr:
    - Can query ALL employees — do NOT filter by emp_id unless specifically asked
    - leave_log status values are exactly: 'PENDING_HR' or 'APPROVED'
    - timesheet_log status values are exactly: 'PENDING_HR' or 'APPROVED'

Timesheet rules (IMPORTANT):
- For ANY query about submitted/logged timesheets → ALWAYS use timesheet_log, NEVER use timesheets table
- timesheet_log columns: id, emp_id, project_id, date, hours, overtime_hours, week_start, week_end,
  status, jira_issue_key, approved_by, approved_at, created_at, updated_at
- There is NO 'project' column in timesheet_log — use project_id
- To get the project name, JOIN with projects table: LEFT JOIN projects p ON tl.project_id = p.project_id
- To get the employee name, JOIN with employees table: LEFT JOIN employees e ON tl.emp_id = e.emp_id
- For ALL submitted/logged timesheet queries:
- You MUST include tl.emp_id as employee_id in SELECT
- You MUST include e.name as employee_name
- You MUST include p.name as project
- Never omit employee_id
- Always show tl.emp_id, employee name (e.name), project name (p.name) in timesheet queries
- Example:
SELECT 
    tl.emp_id AS employee_id,
    e.name AS employee_name,
    p.name AS project,
    tl.date,
    tl.hours,
    tl.overtime_hours,
    tl.status,
    tl.jira_issue_key
FROM timesheet_log tl
LEFT JOIN employees e ON tl.emp_id = e.emp_id
LEFT JOIN projects p ON tl.project_id = p.project_id

Project allocation rules (IMPORTANT):
- For ANY query about assigned hours, allocated hours, hours assigned per project, project allocation, or overtime allowance by project → ALWAYS use project_allocations pa
- NEVER use timesheet_log or timesheets for assigned-hours questions
- Join projects for project name: LEFT JOIN projects p ON pa.project_id = p.project_id
- Join employees for employee name when useful: LEFT JOIN employees e ON pa.emp_id = e.emp_id
- For assigned-hours responses, include:
    pa.emp_id AS employee_id,
    e.name AS employee_name,
    p.name AS project,
    pa.hours_per_week,
    ROUND(pa.hours_per_week / 5.0, 2) AS assigned_hours_per_day,
    pa.overtime_allowed,
    pa.overtime_hours_per_week,
    CASE WHEN UPPER(COALESCE(pa.overtime_allowed, 'NO')) = 'YES' THEN ROUND(COALESCE(pa.overtime_hours_per_week, 0) / 5.0, 2) ELSE 0 END AS overtime_hours_per_day
- If the user asks "for each project" or similar, return one row per allocated project
- Example:
SELECT
    pa.emp_id AS employee_id,
    e.name AS employee_name,
    p.name AS project,
    pa.hours_per_week,
    ROUND(pa.hours_per_week / 5.0, 2) AS assigned_hours_per_day,
    pa.overtime_allowed,
    pa.overtime_hours_per_week,
    CASE WHEN UPPER(COALESCE(pa.overtime_allowed, 'NO')) = 'YES' THEN ROUND(COALESCE(pa.overtime_hours_per_week, 0) / 5.0, 2) ELSE 0 END AS overtime_hours_per_day
FROM project_allocations pa
LEFT JOIN employees e ON pa.emp_id = e.emp_id
LEFT JOIN projects p ON pa.project_id = p.project_id

Service Request rules (IMPORTANT):
- For ANY query about service requests → ALWAYS use service_request_log table
- NEVER use leave_log for service request queries
- service_request_log columns: id, emp_id, category, item, reason, status, jira_issue_key, created_at, updated_at
- category values: software, hardware, asset, access, other
- status values: PENDING_HR, APPROVED, REJECTED
- To get employee name, JOIN with employees: LEFT JOIN employees e ON sr.emp_id = e.emp_id
- For ALL service request queries always include emp_id and employee name
- Example:
SELECT
    sr.emp_id AS employee_id,
    e.name AS employee_name,
    sr.category,
    sr.item,
    sr.reason,
    sr.status,
    sr.created_at
FROM service_request_log sr
LEFT JOIN employees e ON sr.emp_id = e.emp_id\

Incident rules (IMPORTANT):
- For ANY query about incidents → ALWAYS use the incidents table
- incidents columns: id, incident_id, title, description, incident_type,
  severity, status, reported_by, reported_at, occurred_at, resolved_at,
  resolved_by, jira_issue_key
- reported_by stores the emp_id of the employee who reported the incident
- To get the reporter name, JOIN: LEFT JOIN employees e ON i.reported_by = e.emp_id
- For ALL incident queries always include:
    i.incident_id, i.title, i.incident_type, i.severity,
    i.status, i.reported_by, e.name AS reported_by_name,
    i.reported_at, i.jira_issue_key
- Access control for incidents:
    - role = employee → ALWAYS filter: WHERE i.reported_by = '{emp_id}'
    - role = hr → NO filter, return all incidents
- Example for HR (all incidents):
SELECT
    i.incident_id,
    i.title,
    i.incident_type,
    i.severity,
    i.status,
    i.reported_by,
    e.name AS reported_by_name,
    i.reported_at,
    i.jira_issue_key
FROM incidents i
LEFT JOIN employees e ON i.reported_by = e.emp_id
ORDER BY i.reported_at DESC
- Example for employee (own incidents only):
SELECT
    i.incident_id,
    i.title,
    i.incident_type,
    i.severity,
    i.status,
    i.reported_at,
    i.jira_issue_key
FROM incidents i
WHERE i.reported_by = '{emp_id}'
ORDER BY i.reported_at DESC

User question:
{state['query']}
"""


    resp = llm.invoke(prompt)
    content = resp.content

    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and "text" in p:
                parts.append(p["text"])
            else:
                parts.append(str(p))
        sql = "\n".join(parts).strip()
    else:
        sql = str(content).strip()
    logger.info(f"Generated SQL: {sql}")

    if not sql.lower().startswith("select"):
        logger.warning("Non-SELECT query generated, skipping execution")
        return {}

    try:
        with engine.connect() as conn:
            rows = conn.execute(text(sql)).fetchall()
    except Exception:
        logger.exception("SQL execution failed")
        raise

    logger.info(f"Rows returned: {len(rows)}")
    if rows:
        logger.info(f"Sample row: {rows[0]}")

    return {"sql_result": rows}