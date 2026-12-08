"""Rebuild runtime source closure; never cache mutable dependency evidence."""
import json
import subprocess
from pathlib import Path

INSPECTOR = Path(__file__).resolve().parents[1] / "validators" / "source_closure.js"


def inspect_source_closure(spec: Path) -> dict[str, str]:
    process = subprocess.run(["node", str(INSPECTOR), str(spec.resolve())],
                             capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError("Runtime source dependencies cannot be attributed")
    data = json.loads(process.stdout)
    if (set(data) != {"files"} or not isinstance(data["files"], dict)
            or str(spec.resolve()) not in data["files"]):
        raise ValueError("Invalid runtime source closure")
    return data["files"]
