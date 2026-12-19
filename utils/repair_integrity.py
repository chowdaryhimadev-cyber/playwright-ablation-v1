"""Fail closed if a repair changes anything beyond semantic locator arguments."""
import json
import subprocess
from pathlib import Path


def locator_only_repair(before: str, after: str) -> bool:
    inspector = Path(__file__).resolve().parents[1] / "validators" / "repair_integrity.js"
    process = subprocess.run(["node", str(inspector)],
                             input=json.dumps({"before": before, "after": after}).encode("utf-8"),
                             capture_output=True, timeout=30)
    if process.returncode:
        return False
    result = json.loads(process.stdout)
    return result.get("passed") is True and result.get("assertions_unchanged") is True


def monotonic_spec_repair(before: str, after: str) -> bool:
    """Allow spec repairs that never delete or weaken assertions."""
    inspector = Path(__file__).resolve().parents[1] / "validators" / "repair_integrity.js"
    process = subprocess.run(["node", str(inspector)],
                             input=json.dumps({"before": before, "after": after, "mode": "monotonic_spec"}).encode("utf-8"),
                             capture_output=True, timeout=30)
    if process.returncode:
        return False
    result = json.loads(process.stdout)
    return result.get("passed") is True
