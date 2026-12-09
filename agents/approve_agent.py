import os, re, requests
from datetime import date, timedelta, datetime
from utils.logger import get_logger

logger = get_logger("approve")

MCP_LEAVE_APPROVE_URL     = os.getenv("MCP_LEAVE_APPROVE_URL", "http://localhost:9000/leave/approve")
MCP_TIMESHEET_APPROVE_URL = os.getenv("MCP_TIMESHEET_APPROVE_URL", "http://localhost:9000/timesheet/approve")
MCP_SR_APPROVE_URL        = os.getenv("MCP_SR_APPROVE_URL", "http://localhost:9000/service-request/approve")


def get_week_start(d: date) -> str:
    return (d - timedelta(days=d.weekday())).isoformat()


def extract_jira_key(query: str) -> str | None:
    """Extract Jira-style timesheet key like TIM-24"""
    match = re.search(r'\bTIM-\d+\b', query, re.IGNORECASE)
    return match.group(0).upper() if match else None


def extract_date(query: str) -> str | None:
    """
    Extract dates from natural language:
    - "11 march", "march 11", "2026-03-11", "today", "yesterday"
    """
    today = date.today()

    if "today" in query.lower():
        return today.isoformat()
    if "yesterday" in query.lower():
        return (today - timedelta(days=1)).isoformat()

    # ISO format: 2026-03-11
    match = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', query)
    if match:
        return match.group(1)

    # Natural language: "11 march" or "march 11"
    months = {
        "january": 1, "february": 2, "march": 3, "april": 4,
        "may": 5, "june": 6, "july": 7, "august": 8,
        "september": 9, "october": 10, "november": 11, "december": 12
    }
    for month_name, month_num in months.items():
        # "11 march" or "march 11"
        match = re.search(
            rf'\b(\d{{1,2}})\s+{month_name}\b|\b{month_name}\s+(\d{{1,2}})\b',
            query.lower()
        )
        if match:
            day = int(match.group(1) or match.group(2))
            year = today.year
            try:
                return date(year, month_num, day).isoformat()
            except ValueError:
                pass

    return None


def extract_item(query: str) -> str | None:
    patterns = [
        r"approve\s+(?:the\s+)?(.+?)\s+service\s+request\s+(?:of|for)\s+E\d+",
        r"approve\s+(?:the\s+)?(.+?)\s+request\s+(?:of|for)\s+E\d+",
        r"approve\s+(?:the\s+)?(.+?)\s+(?:of|for)\s+E\d+",
    ]
    for pattern in patterns:
        match = re.search(pattern, query, re.IGNORECASE)
        if match:
            item = match.group(1).strip()
            if item.lower() not in {"leave", "timesheet", "the", "a", "an", "request"}:
                logger.info(f"Extracted item: {item}")
                return item
    return None


def approve_agent(state):
    logger.info("Approve agent started")

    user      = state.get("user", {})
    role      = user.get("role")
    hr_emp_id = user.get("emp_id")

    if role != "hr":
        return {"action_status": "Unauthorized: Only HR can approve requests."}

    query = state["query"]
    q     = query.lower()

    # Extract emp_id
    match = re.search(r'\bE\d{3,}\b', query, re.IGNORECASE)
    if not match:
        return {"action_status": "Could not find employee ID. Please provide the employee ID to approve the timesheet."}
    emp_id = match.group(0).upper()
    logger.info(f"emp_id extracted: {emp_id}")

    # ── Route to correct MCP endpoint ────────────────────────────────────────

    if "timesheet" in q or extract_jira_key(query):
        payload = {"emp_id": emp_id, "hr_emp_id": hr_emp_id}

        jira_key = extract_jira_key(query)
        extracted_date = extract_date(query)

        if jira_key:
            # e.g. "approve TIM-24 for E007"
            logger.info(f"Approving timesheet by Jira key: {jira_key}")
            payload["jira_issue_key"] = jira_key

        elif extracted_date:
            # e.g. "approve 11 march timesheet for E007"
            logger.info(f"Approving timesheet by date: {extracted_date}")
            payload["date"] = extracted_date

        else:
            # e.g. "approve timesheet for E007" — approve all pending
            logger.info(f"Approving all pending timesheets for {emp_id}")

        url = MCP_TIMESHEET_APPROVE_URL

    elif "leave" in q:
        logger.info("Approving leave")
        url     = MCP_LEAVE_APPROVE_URL
        payload = {"emp_id": emp_id, "hr_emp_id": hr_emp_id}

    else:
        item = extract_item(query)
        logger.info(f"Approving service request | item={item}")
        url     = MCP_SR_APPROVE_URL
        payload = {"emp_id": emp_id, "hr_emp_id": hr_emp_id, "item": item}

    logger.info(f"Calling MCP approve at {url} with payload: {payload}")

    response = requests.post(
        url,
        json=payload,
        headers={"X-MCP-TOKEN": os.getenv("MCP_TOKEN")}
    )

    if response.status_code in (400, 404):
        try:
            msg = (
                response.json().get("error")
                or response.json().get("description")
                or response.text
            )
        except Exception:
            msg = response.text or "Request failed."
        return {"action_status": msg}

    response.raise_for_status()
    return {"action_status": response.json().get("message", "Approved successfully.")}