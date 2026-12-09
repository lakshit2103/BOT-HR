import os
import json
from pathlib import Path
from utils.logger import get_logger

logger = get_logger("user_context")

USER_MAP_PATH = Path("config/user_mapping.json")


def _load_map() -> dict:
    # 1. Try env var first (production)
    raw = os.getenv("USER_MAPPING_JSON", "").strip()
    if raw:
        try:
            mapping = json.loads(raw)
            logger.info(f"User mapping loaded from env var ({len(mapping)} users)")
            return mapping
        except json.JSONDecodeError as e:
            logger.error(f"USER_MAPPING_JSON is invalid JSON: {e}")

    # 2. Fallback to file (local dev)
    if USER_MAP_PATH.exists():
        with USER_MAP_PATH.open() as f:
            mapping = json.load(f)
        logger.info(f"User mapping loaded from file ({len(mapping)} users)")
        return mapping

    logger.warning("No user mapping found — all users will be anonymous")
    return {}


def get_user_context(auth_id: str) -> dict | None:
    """Look up user by their JWT id/sub. Returns dict or None."""
    if not auth_id:
        return None
    data = _load_map()
    user = data.get(auth_id)
    if user:
        return {"emp_id": user["emp_id"], "role": user.get("role", "employee")}
    return None


def get_user_context_by_email(email: str) -> dict | None:
    """Look up user by email. Returns dict or None."""
    if not email:
        return None
    data = _load_map()
    for user in data.values():
        if user.get("email", "").lower() == email.lower():
            return {"emp_id": user["emp_id"], "role": user.get("role", "employee")}
    return None


def get_user_context_by_any(user_obj: dict) -> dict | None:
    """Tries id → sub → email. Works for Slack, OpenWebUI, and JWT payloads."""
    if not user_obj:
        return None

    # Try direct ID match
    for key in ("id", "sub"):
        val = user_obj.get(key, "")
        if val:
            ctx = get_user_context(val)
            if ctx:
                return ctx

    # Fallback to email
    email = user_obj.get("email", "")
    if email:
        ctx = get_user_context_by_email(email)
        if ctx:
            return ctx

    return None