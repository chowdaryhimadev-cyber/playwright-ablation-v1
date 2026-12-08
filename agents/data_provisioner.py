"""
agents/data_provisioner.py
==========================
Data Provisioning Layer — PRODUCTION HARDENED v2.

Key production fixes:
1. RUN_ID injection: Every generated email/username gets a unique suffix
   derived from a short run ID (timestamp + 4 random chars). This prevents
   unique-constraint failures across test runs on any real database.
2. Environment variable override: Set TEST_DATA_FILE env var to point to
   a different JSON file per environment (staging, prod, local).
3. Graceful fallback: If the file is missing, returns built-in safe defaults
   (never crashes the pipeline).
"""

import json
import os
import random
import string
import time
from pathlib import Path

from logger import StructuredLogger

log = StructuredLogger("DataProvisioner")

# --------------------------------------------------------------------------
# Run ID — unique per pipeline execution. Stays stable within one run so
# all modules share the same test user for cross-module flows (e.g. sign up
# on /register then check on /profile).
# --------------------------------------------------------------------------
_RUN_ID: str = (
    str(int(time.time()))[-6:]  # last 6 digits of unix timestamp
    + "".join(random.choices(string.ascii_lowercase, k=4))
)

# --------------------------------------------------------------------------
# Defaults — used when test_data.json is missing. Safe for any site.
# --------------------------------------------------------------------------
_SAFE_DEFAULTS: dict = {
    "users": {
        "standard_user": {
            "email": f"testuser_{_RUN_ID}@example.com",
            "username": f"testuser_{_RUN_ID}",
            "password": os.environ.get("TEST_PASSWORD", "Password123!"),
        },
        "admin_user": {
            "email": f"admin_{_RUN_ID}@example.com",
            "username": f"admin_{_RUN_ID}",
            "password": os.environ.get("TEST_PASSWORD", "AdminPassword123!"),
        },
    },
    "checkout_details": {
        "first_name": "Test",
        "last_name": "User",
        "postal_code": "90210",
    },
    "search_queries": ["laptop", "wireless mouse"],
    "_run_id": _RUN_ID,
}


def _inject_run_id(data: dict, run_id: str) -> dict:
    """
    Recursively walk the JSON and inject run_id into any string value that
    looks like an email or username field. Modifies a deep copy.
    """
    import copy
    data = copy.deepcopy(data)

    def _walk(obj):
        if isinstance(obj, dict):
            for key, val in obj.items():
                if isinstance(val, str):
                    # Inject run_id into email-looking values
                    if "@" in val and "." in val.split("@")[-1]:
                        parts = val.split("@")
                        obj[key] = f"{parts[0]}_{run_id}@{parts[1]}"
                    # Inject run_id into username-looking values
                    elif key.lower() in ("username", "user", "login", "user_name"):
                        obj[key] = f"{val}_{run_id}"
                elif isinstance(val, (dict, list)):
                    _walk(val)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(data)
    # Always expose the run_id itself so tests can use it in assertions
    data["_run_id"] = run_id
    return data


def load_test_data() -> str:
    """
    Loads test data from the configured JSON file, injects a unique RUN_ID
    into all email and username fields, and returns the data as a formatted
    JSON string for injection into the LLM prompt.

    Environment variable override:
        TEST_DATA_FILE=path/to/my_data.json
    """
    data_file = Path(os.getenv("TEST_DATA_FILE") or "test_data.json")

    if not data_file.is_file():
        log.warning("test_data_file_not_found_using_defaults", file=str(data_file))
        stamped = _inject_run_id(_SAFE_DEFAULTS, _RUN_ID)
        return json.dumps(stamped, indent=2)

    try:
        content = data_file.read_text(encoding="utf-8")
        parsed = json.loads(content)
        stamped = _inject_run_id(parsed, _RUN_ID)
        log.info("test_data_loaded", run_id=_RUN_ID, keys=list(stamped.keys()))
        return json.dumps(stamped, indent=2)
    except json.JSONDecodeError as e:
        log.error("test_data_invalid_json", error=str(e), file=str(data_file))
        stamped = _inject_run_id(_SAFE_DEFAULTS, _RUN_ID)
        return json.dumps(stamped, indent=2)
    except Exception as e:
        log.error("test_data_load_error", error=str(e))
        return json.dumps(_SAFE_DEFAULTS, indent=2)
