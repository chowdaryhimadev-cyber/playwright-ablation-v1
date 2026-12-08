import hashlib
import subprocess
import datetime
import uuid
from pathlib import Path


def build_evidence(module_slug: str, test_dir: str = "output/tests", spec_file_path: str = None) -> dict:
    """
    Builds per-test-file cryptographic evidence for a single RTM row.
    Binds the specific .spec.ts file to its SHA-256 and the current git commit.
    Without this, the RTM is a test report. With this, it is a compliance artifact.
    """
    spec_path = None
    if spec_file_path:
        p = Path(spec_file_path)
        if p.exists():
            spec_path = p

    if not spec_path:
        # Strip any bracketed prefixes if passed (e.g. [CHAOS] dashboard -> dashboard)
        clean_slug = module_slug
        if clean_slug.startswith("[") and "]" in clean_slug:
            clean_slug = clean_slug.split("]", 1)[1].strip().replace("/", "").replace(".", "_")

        candidates = [
            Path(test_dir) / f"{clean_slug}.spec.ts",
            Path(test_dir) / "adversarial" / f"{clean_slug}.adversarial.spec.ts",
            Path(test_dir) / "visual" / f"{clean_slug}.visual.spec.ts",
            Path(test_dir) / "journeys" / f"{clean_slug}.journey.spec.ts",
        ]
        for c in candidates:
            if c.exists():
                spec_path = c
                break

    if spec_path and spec_path.exists():
        sha256 = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        file_ref = spec_path.name
    else:
        sha256 = "test_file_not_found"
        file_ref = f"{module_slug}.spec.ts (not found)"

    try:
        git_hash = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.STDOUT,
            timeout=2,
        ).decode().strip()
    except Exception:
        git_hash = "git-unavailable"

    try:
        npx_cmd = "npx.cmd" if subprocess.os.name == "nt" else "npx"
        pw_raw = subprocess.check_output(
            [npx_cmd, "playwright", "--version"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode().strip()
        browser_version = pw_raw if pw_raw else "unknown"
    except Exception:
        browser_version = "unknown"

    return {
        "test_file": file_ref,
        "test_file_sha256": sha256,
        "git_commit": git_hash,
        "browser_version": browser_version,
        "run_id": str(uuid.uuid4()),
        "run_timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "approver": None,
        "approved_at": None,
    }


def get_run_metadata(test_dir: str = "output/tests") -> dict:
    """
    Collects cryptographic and environmental metadata for the RTM report
    to ensure non-repudiation and compliance traceability.
    """
    # 1. SHA-256 of all generated test files combined
    hasher = hashlib.sha256()
    test_path = Path(test_dir)
    if test_path.exists():
        test_files = sorted(test_path.glob("*.spec.ts"))
        for f in test_files:
            hasher.update(f.read_bytes())
        test_hash = hasher.hexdigest() if test_files else "no_tests_found"
    else:
        test_hash = "test_dir_not_found"

    # 2. Git commit hash
    try:
        git_hash = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.STDOUT,
            timeout=2,
        ).decode().strip()
    except Exception:
        git_hash = "unknown_commit"

    # 3. Execution Engine version (Playwright)
    try:
        npx_cmd = "npx.cmd" if subprocess.os.name == "nt" else "npx"
        pw_out = subprocess.check_output(
            [npx_cmd, "playwright", "--version"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode().strip()
        browser_ver = f"Playwright {pw_out.split(' ')[-1]}" if "Version" in pw_out else pw_out
    except Exception:
        browser_ver = "unknown_engine"

    # 4. SHA-256 of the Seed File
    seed_path = Path("tests/seed.spec.ts")
    if seed_path.exists():
        seed_hash = hashlib.sha256(seed_path.read_bytes()).hexdigest()
    else:
        seed_hash = "no_seed_file_found"

    return {
        "run_id": str(uuid.uuid4()),
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "test_suite_sha256": test_hash,
        "seed_file_sha256": seed_hash,
        "git_commit": git_hash,
        "execution_engine": browser_ver,
        "approver": None,
        "approved_at": None,
    }
