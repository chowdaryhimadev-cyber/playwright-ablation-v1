"""
dashboard/server.py - QA Automation Compiler & Action-Ablation Verification UI
================================================================================
FastAPI server providing a local web interface for launching workflow
compilation runs, streaming live console/browser telemetry, and inspecting
generated Page Object Model specs, AST gate status, and Action Ablation verdicts.

Run standalone:
    python -m uvicorn dashboard.server:app --host 127.0.0.1 --port 8000 --reload
"""

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import AsyncGenerator, Dict, Any, Optional

from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Ensure optional custom Node.js directory is discoverable for validator scripts and subshells
_node_dir = os.environ.get("NODE_BIN_DIR", "").strip()
if _node_dir and os.path.isdir(_node_dir) and _node_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _node_dir + os.pathsep + os.environ.get("PATH", "")

app = FastAPI(title="AMATAF Real-time Pipeline Dashboard")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent.parent
UPLOADS_DIR = BASE_DIR / "dashboard" / "uploads"
OUTPUT_DIR = BASE_DIR / "output"
STATIC_DIR = BASE_DIR / "dashboard" / "static"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

PW_REPORT_DIR = OUTPUT_DIR / "playwright-report"
PW_REPORT_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/playwright-report", StaticFiles(directory=str(PW_REPORT_DIR), html=True), name="playwright-report")

TEST_RESULTS_DIR = OUTPUT_DIR / "test-results"
TEST_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/test-results", StaticFiles(directory=str(TEST_RESULTS_DIR)), name="test-results")

# Global execution state
execution_state: Dict[str, Any] = {
    "run_id": None,
    "verdict_counts": {},
    "status": "IDLE",  # IDLE, RUNNING, COMPLETED, FAILED, ABORTED
    "target_url": "",
    "prd_source": "",
    "start_time": None,
    "end_time": None,
    "exit_code": None,
    "current_phase": "READY",
    "metrics": {
        "discovered_modules": 0,
        "tests_passed": 0,
        "tests_failed": 0,
        "healed_prs": 0,
        "judge_score": "0.0",
        "vector_recalls": 0,
    },
    "process": None
}

subscribers: set = set()
log_history: list = []


async def broadcast_event(msg: Dict[str, Any]):
    """Broadcast an event to all connected SSE clients and record in log history."""
    log_history.append(msg)
    if len(log_history) > 1000:
        log_history.pop(0)
    for q in list(subscribers):
        try:
            await q.put(msg)
        except Exception:
            pass


async def sse_event_generator() -> AsyncGenerator[str, None]:
    """Yield live telemetry and log events to connected SSE clients with historical replay."""
    client_queue: asyncio.Queue = asyncio.Queue()
    subscribers.add(client_queue)

    try:
        # Send initial state snapshot immediately
        initial_payload = json.dumps({
            "type": "STATE_SYNC",
            "state": {k: v for k, v in execution_state.items() if k != "process"}
        })
        yield f"data: {initial_payload}\n\n"

        # Replay past logs for this run so reconnecting clients never see an empty console
        for past_msg in log_history[-300:]:
            yield f"data: {json.dumps(past_msg)}\n\n"

        while True:
            try:
                msg = await asyncio.wait_for(client_queue.get(), timeout=15.0)
                yield f"data: {json.dumps(msg)}\n\n"
            except asyncio.TimeoutError:
                # Keep-alive heartbeat ping
                yield f": heartbeat\n\n"
    finally:
        subscribers.discard(client_queue)


def parse_log_telemetry(line: str):
    """Dynamically parse stdout/stderr from main_v5.py to update metrics and pipeline phase."""
    text = line.strip()
    if not text:
        return

    # Detect Phase Transitions
    phase_match = re.search(r"phase_start\s*\|\s*\{'phase':\s*'([^']+)'\}", text)
    if phase_match:
        execution_state["current_phase"] = phase_match.group(1)

    # Detect Modules Discovered
    disc_match = re.search(r"discovered_modules\s*\|\s*\{'count':\s*(\d+)\}", text)
    if disc_match:
        execution_state["metrics"]["discovered_modules"] = int(disc_match.group(1))

    # Detect Self-Healing PR generation
    if "self_healing_pr_generated" in text:
        execution_state["metrics"]["healed_prs"] += 1

    # Detect Vector Memory indexing or recall
    if "healed_failure_vector_indexed" in text or "similar_failures_recalled" in text:
        execution_state["metrics"]["vector_recalls"] += 1

    # Detect Judge evaluations
    judge_match = re.search(r"healing_judge_evaluation_completed\s*\|\s*\{[^}]*'score':\s*([\d\.]+)", text)
    if judge_match:
        execution_state["metrics"]["judge_score"] = judge_match.group(1)

    # Detect Auditor / Test execution metrics
    if "tests passed" in text.lower() or "passed cleanly" in text.lower():
        pass_match = re.search(r"(\d+)/(\d+)\s*passed", text)
        if pass_match:
            execution_state["metrics"]["tests_passed"] = int(pass_match.group(1))


async def run_pipeline_subprocess(cmd: list, extra_env: Optional[Dict[str, str]] = None,
                                  run_id: Optional[str] = None, target_url: str = ""):
    """Executes the pipeline CLI asynchronously and broadcasts lines to SSE clients."""
    execution_state["status"] = "RUNNING"
    execution_state["run_id"] = run_id
    execution_state["verdict_counts"] = {}
    execution_state["start_time"] = datetime.now().isoformat()
    execution_state["end_time"] = None
    execution_state["exit_code"] = None
    execution_state["current_phase"] = "INITIALIZATION"
    execution_state["metrics"] = {
        "discovered_modules": 0,
        "tests_passed": 0,
        "tests_failed": 0,
        "healed_prs": 0,
        "judge_score": "0.0",
        "vector_recalls": 0,
    }

    log_history.clear()
    await broadcast_event({
        "type": "SYSTEM",
        "text": "Launching QA run " + str(run_id),
        "timestamp": datetime.now().strftime("%H:%M:%S")
    })

    sub_env = os.environ.copy()
    sub_env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        sub_env.update(extra_env)
    if "--headed" in cmd:
        sub_env["HEADED"] = "1"
        sub_env["PLAYWRIGHT_HEADED"] = "1"

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(BASE_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=sub_env
        )
        execution_state["process"] = proc

        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode(errors="replace")
            if execution_state.get('run_id') != run_id:
                continue
            parse_log_telemetry(line)

            # Categorize line
            category = "STDOUT"
            if "[ERROR]" in line or "Traceback" in line or "FAILED" in line:
                category = "ERROR"
            elif "[WARN]" in line:
                category = "WARN"
            elif "reflexion_critique_generated" in line:
                category = "CRITIQUE"
            elif "healing_judge_evaluation" in line:
                category = "JUDGE"
            elif "self_healing" in line or "healed" in line.lower():
                category = "HEALER"
            elif "[INFO]" in line:
                category = "INFO"

            await broadcast_event({
                "type": "LOG",
                "category": category,
                "text": line.rstrip(),
                "phase": execution_state["current_phase"],
                "metrics": execution_state["metrics"],
                "timestamp": datetime.now().strftime("%H:%M:%S")
            })

        child_exit = await proc.wait()
        if execution_state.get('run_id') != run_id:
            return
        from engine.run_reports import completion_status
        exit_code, counts, evidence_error = completion_status(BASE_DIR / 'qa-artifacts', run_id or '',
                                                              target_url, child_exit)
        execution_state["verdict_counts"] = counts
        execution_state["evidence_error"] = evidence_error
        execution_state["metrics"]["tests_passed"] = counts.get('PASSED', 0)
        execution_state["metrics"]["tests_failed"] = counts.get('FAILED', 0)
        execution_state["exit_code"] = exit_code
        execution_state["status"] = "COMPLETED" if exit_code == 0 else "FAILED"
        execution_state["end_time"] = datetime.now().isoformat()
        execution_state["current_phase"] = "MISSION_FINISHED"

        status_msg = "All required checks passed with linked evidence." if exit_code == 0 else f"Run finished with findings or incomplete verification (exit {exit_code})."
        await broadcast_event({
            "type": "SYSTEM",
            "text": status_msg,
            "exit_code": exit_code,
            "status": execution_state["status"],
            "run_id": run_id,
            "verdict_counts": counts,
            "metrics": execution_state["metrics"],
            "timestamp": datetime.now().strftime("%H:%M:%S")
        })

    except Exception as e:
        if execution_state.get('run_id') != run_id:
            return
        execution_state["status"] = "FAILED"
        execution_state["exit_code"] = 2
        execution_state["end_time"] = datetime.now().isoformat()
        await broadcast_event({
            "type": "SYSTEM",
            "text": f"💥 Orchestrator Exception: {str(e)}",
            "status": "FAILED",
            "timestamp": datetime.now().strftime("%H:%M:%S")
        })
    finally:
        if execution_state.get('run_id') == run_id:
            execution_state["process"] = None


@app.post("/api/run")
async def start_pipeline(
    url: str = Form(...),
    prd_text: Optional[str] = Form(None),
    prd_file: Optional[UploadFile] = File(None),
    headed: bool = Form(False),
    adversarial: bool = Form(False),
    suites: Optional[str] = Form(None),
    test_email: Optional[str] = Form(None),
    test_password: Optional[str] = Form(None),
):
    if execution_state["status"] == "RUNNING":
        proc = execution_state.get("process")
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        execution_state["status"] = "IDLE"

    target_url = url.strip()
    if not target_url.startswith(("http://", "https://")):
        target_url = f"https://{target_url}"
    target_url = target_url.rstrip('/')
    execution_state["target_url"] = target_url

    # Resolve PRD or Natural Language Workflow
    prd_path: Path
    if prd_file and prd_file.filename:
        filename = f"upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{prd_file.filename}"
        prd_path = UPLOADS_DIR / filename
        with open(prd_path, "wb") as buffer:
            shutil.copyfileobj(prd_file.file, buffer)
        execution_state["prd_source"] = prd_file.filename
    elif prd_text and prd_text.strip():
        content = prd_text.strip()
        prd_path = UPLOADS_DIR / f"prompt_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        prd_path.write_text(content, encoding="utf-8")
        execution_state["prd_source"] = "Natural Language Criteria"
    else:
        content = "# Application Test Plan\n\nVerify application landing page, interactive elements, navigation, and layout."
        prd_path = UPLOADS_DIR / f"default_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        prd_path.write_text(content, encoding="utf-8")
        execution_state["prd_source"] = "Default Verification Criteria"

    # Clean stale live frame from previous runs
    (OUTPUT_DIR / "live_frame.png").unlink(missing_ok=True)

    # Assemble CLI Command (pointing to main_v5.py)
    from utils.naming import get_auth_state_path
    auth_file = get_auth_state_path(target_url)
    python_bin = sys.executable
    run_id = uuid4().hex

    if prd_file and prd_file.filename:
        cmd = [python_bin, "-u", "main_v5.py", "--prd", str(prd_path), "--url", target_url, "--run-id", run_id]
    else:
        workflow_text = prd_text.strip() if (prd_text and prd_text.strip()) else "Verify application landing page, interactive elements, navigation, and layout."
        cmd = [python_bin, "-u", "main_v5.py", "--workflow", workflow_text, "--url", target_url, "--run-id", run_id]

    if suites and suites.strip():
        suite_list = [s.strip() for s in suites.split(',') if s.strip()]
        if suite_list:
            cmd.append("--suites")
            cmd.extend(suite_list)
    
    extra_env = {}
    if test_email and test_password:
        extra_env["TEST_EMAIL"] = test_email.strip()
        extra_env["TEST_PASSWORD"] = test_password.strip()
        cmd.append("--use-auth")
    else:
        # Default to unauthenticated run unless credentials provided
        cmd.append("--no-auth")

    if headed:
        cmd.append("--headed")
    if adversarial:
        cmd.append("--force-codegen")

    execution_state.update(status='RUNNING', run_id=run_id, verdict_counts={}, exit_code=None)
    asyncio.create_task(run_pipeline_subprocess(cmd, extra_env=extra_env, run_id=run_id, target_url=target_url))

    return JSONResponse({
        "status": "STARTED",
        "run_id": run_id,
        "target_url": target_url,
        "prd_source": execution_state["prd_source"],
        "cmd": cmd
    })


@app.get("/api/specs")
async def get_generated_specs():
    """Returns list and source code of all generated Playwright .spec.ts files."""
    specs = []
    tests_dir = OUTPUT_DIR / "tests"
    if tests_dir.exists():
        for f in tests_dir.glob("*.spec.ts"):
            try:
                code = f.read_text(encoding="utf-8")
                specs.append({
                    "name": f.name,
                    "stem": f.stem,
                    "code": code,
                    "size_bytes": f.stat().st_size,
                    "modified": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                })
            except Exception:
                pass
    return JSONResponse({"specs": specs, "count": len(specs)})


_RUN_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")


def _validate_run_id(run_id: str) -> str:
    if not run_id or ".." in run_id or "/" in run_id or "\\" in run_id or not _RUN_ID_RE.match(run_id):
        raise HTTPException(status_code=400, detail="Invalid run_id")
    artifacts_root = (BASE_DIR / "qa-artifacts").resolve()
    candidate = (artifacts_root / run_id).resolve()
    if candidate.parent != artifacts_root:
        raise HTTPException(status_code=400, detail="Invalid run_id")
    return run_id


def _dismissed_file() -> Path:
    return BASE_DIR / "qa-artifacts" / ".dismissed_runs.json"


def _load_dismissed_runs() -> set[str]:
    p = _dismissed_file()
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except Exception:
        return set()


def _save_dismissed_runs(dismissed: set[str]) -> None:
    p = _dismissed_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(dismissed), indent=2), encoding="utf-8")


def _extract_host(url: str) -> str:
    if not url:
        return "local-run"
    cleaned = re.sub(r"^https?://", "", url.strip())
    return cleaned.split("/")[0] or "local-run"


def _read_run_metadata(run_dir: Path) -> Optional[Dict[str, Any]]:
    verdict_path = run_dir / "verdict.json"
    workspace_path = run_dir / "workspace.json"
    summary_path = run_dir / "summary.json"
    tests_dir = run_dir / "output" / "tests"
    has_specs = tests_dir.exists() and any(tests_dir.glob("*.spec.ts"))
    if not (verdict_path.exists() or workspace_path.exists() or summary_path.exists() or has_specs):
        return None

    url = ""
    prompt = ""
    status = "COMPILED" if has_specs else "IDLE"
    phase = "COMPILED" if has_specs else "DISK_RUN"
    ablation = "NONE"

    if workspace_path.exists():
        try:
            ws = json.loads(workspace_path.read_text(encoding="utf-8"))
            url = str(ws.get("target_url") or ws.get("url") or "")
            prompt = str(ws.get("prompt") or ws.get("workflow") or "")
        except Exception:
            pass

    if verdict_path.exists():
        try:
            vd = json.loads(verdict_path.read_text(encoding="utf-8"))
            exit_code = vd.get("exit_code")
            counts = vd.get("counts") or {}
            if exit_code == 0 or (counts.get("PASSED", 0) > 0 and counts.get("FAILED", 0) == 0):
                status = "PASSED"
                phase = "VERIFIED"
            elif exit_code is not None or counts.get("FAILED", 0) > 0:
                status = "FAILED"
                phase = "VERIFIED"
            if vd.get("ablation") in ("KILLED", "SURVIVED"):
                ablation = vd["ablation"]
            elif vd.get("ablation_verdict") in ("KILLED", "SURVIVED"):
                ablation = vd["ablation_verdict"]
            if not url:
                for suite_items in (vd.get("outcomes_by_suite") or {}).values():
                    for item in suite_items or []:
                        cid = str(item.get("check_id") or "")
                        if cid.startswith("http"):
                            url = cid
                            break
                    if url:
                        break
        except Exception:
            pass

    for ab_file in (run_dir / "ablation.json", run_dir / "ablation_result.json"):
        if ab_file.exists():
            try:
                ab_data = json.loads(ab_file.read_text(encoding="utf-8"))
                v = str(ab_data.get("verdict") or ab_data.get("ablation") or "").upper()
                if v in ("KILLED", "SURVIVED"):
                    ablation = v
                    break
            except Exception:
                pass

    req_txt = run_dir / "input" / "requirements.txt"
    if not prompt and req_txt.exists():
        try:
            prompt = req_txt.read_text(encoding="utf-8", errors="replace").strip()[:300]
        except Exception:
            pass

    if has_specs and (not prompt or not url):
        try:
            first_spec = next(sorted(tests_dir.glob("*.spec.ts")).__iter__())
            spec_text = first_spec.read_text(encoding="utf-8", errors="replace")
            if not prompt:
                m_title = re.search(r'test\("([^"]+)"', spec_text)
                if m_title:
                    prompt = m_title.group(1)
            if not url:
                m_url = re.search(r'page\.goto\([^"\']*["\'](https?://[^"\']+)["\']', spec_text)
                if m_url:
                    url = m_url.group(1)
        except Exception:
            pass

    if not prompt:
        prompt = f"Run {run_dir.name}"

    mtime = run_dir.stat().st_mtime
    return {
        "id": run_dir.name,
        "run_id": run_dir.name,
        "url": url,
        "host": _extract_host(url),
        "prompt": prompt,
        "status": status,
        "phase": phase,
        "ablation": ablation,
        "timestamp": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "ts": int(mtime * 1000),
        "source": "disk",
    }


@app.get("/api/runs")
async def list_previous_runs():
    """Scan qa-artifacts/ for completed runs and return normalized metadata sorted newest-first."""
    runs = []
    artifacts_dir = BASE_DIR / "qa-artifacts"
    dismissed = _load_dismissed_runs()
    if artifacts_dir.exists():
        dirs = [
            e for e in artifacts_dir.iterdir()
            if e.is_dir() and not e.name.startswith(".") and e.name not in dismissed
        ]
        dirs.sort(key=lambda e: e.stat().st_mtime, reverse=True)
        for entry in dirs:
            meta = _read_run_metadata(entry)
            if meta is not None:
                runs.append(meta)
                if len(runs) >= 50:
                    break
    return JSONResponse({"runs": runs})


@app.get("/api/runs/{run_id}")
async def get_run_artifacts(run_id: str):
    """Return full artifacts (spec_code, pom_code, ir_json, logs) for a disk-backed run."""
    safe_id = _validate_run_id(run_id)
    if safe_id in _load_dismissed_runs():
        raise HTTPException(status_code=404, detail="Run not found")
    run_dir = BASE_DIR / "qa-artifacts" / safe_id
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail="Run not found")

    meta = _read_run_metadata(run_dir) or {
        "id": safe_id,
        "run_id": safe_id,
        "url": "",
        "host": "local-run",
        "prompt": f"Run {safe_id}",
        "status": "IDLE",
        "phase": "DISK_RUN",
        "ablation": "NONE",
        "timestamp": datetime.fromtimestamp(run_dir.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "ts": int(run_dir.stat().st_mtime * 1000),
        "source": "disk",
    }

    spec_code = ""
    pom_code = ""
    ir_json = None
    logs: list[str] = []

    tests_dir = run_dir / "output" / "tests"
    if tests_dir.exists():
        for f in sorted(tests_dir.glob("*.spec.ts")):
            spec_code = f.read_text(encoding="utf-8", errors="replace")
            break

    pages_dir = run_dir / "output" / "pages"
    if pages_dir.exists():
        for f in sorted(pages_dir.glob("*Page.ts")):
            if f.name not in ("BasePage.ts", "BaseComponent.ts"):
                pom_code = f.read_text(encoding="utf-8", errors="replace")
                break

    for ir_dir in (run_dir / "output" / "ir", run_dir / "handoffs"):
        if ir_dir.exists():
            for f in sorted(ir_dir.glob("*.json")):
                try:
                    ir_json = json.loads(f.read_text(encoding="utf-8", errors="replace"))
                    break
                except Exception:
                    pass
            if ir_json is not None:
                break

    for log_file in sorted(run_dir.glob("*.log")):
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            logs.extend(lines[-100:])
        except Exception:
            pass

    return JSONResponse({
        **meta,
        "spec_code": spec_code,
        "pom_code": pom_code,
        "ir_json": ir_json,
        "logs": logs[-200:],
    })


@app.delete("/api/runs/{run_id}")
async def delete_run(run_id: str):
    """Safely dismiss/hide a single disk-backed session without path traversal."""
    safe_id = _validate_run_id(run_id)
    run_dir = BASE_DIR / "qa-artifacts" / safe_id
    dismissed = _load_dismissed_runs()
    if not run_dir.is_dir() or safe_id in dismissed:
        raise HTTPException(status_code=404, detail="Run not found")
    dismissed.add(safe_id)
    _save_dismissed_runs(dismissed)
    return JSONResponse({"ok": True, "deleted": safe_id})


class ExportBundleRequest(BaseModel):
    spec_code: str = ""
    pom_code: str = ""
    ir_json: Optional[Dict[str, Any]] = None
    run_id: Optional[str] = None


@app.post("/api/export-bundle")
async def export_bundle(req: ExportBundleRequest) -> Response:
    if not req.spec_code and not req.pom_code and not req.ir_json:
        raise HTTPException(status_code=400, detail="No compiled test artifacts available to export.")

    ir_dict = req.ir_json if isinstance(req.ir_json, dict) else {}
    module_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(ir_dict.get("module_name") or req.run_id or "compiled_test")).strip("_") or "compiled_test"
    pom_class = re.sub(r"[^a-zA-Z0-9_]+", "", str(ir_dict.get("pom_class_name") or "GeneratedPage")) or "GeneratedPage"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if req.spec_code:
            zf.writestr(f"tests/{module_name}.spec.ts", req.spec_code)
        if req.pom_code:
            zf.writestr(f"pages/{pom_class}.ts", req.pom_code)
        from utils.base_pom_templates import ensure_base_pom_files
        with tempfile.TemporaryDirectory() as tmp_dir:
            pages_tmp = Path(tmp_dir) / "pages"
            pages_tmp.mkdir(parents=True, exist_ok=True)
            ensure_base_pom_files(pages_tmp)
            for helper_name in ("BasePage.ts", "BaseComponent.ts"):
                helper_path = pages_tmp / helper_name
                if helper_path.exists():
                    zf.writestr(f"pages/{helper_name}", helper_path.read_text(encoding="utf-8"))
        if req.ir_json is not None:
            zf.writestr(f"ir/{module_name}.ir.json", json.dumps(req.ir_json, indent=2))

    filename = f"{module_name}-playwright-bundle.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/abort")
@app.post("/api/stop")
async def abort_pipeline():
    proc = execution_state.get("process")
    if proc and execution_state["status"] == "RUNNING":
        try:
            proc.terminate()
            execution_state["status"] = "ABORTED"
            await broadcast_event({
                "type": "SYSTEM",
                "text": "🛑 Mission manually aborted by user.",
                "timestamp": datetime.now().strftime("%H:%M:%S")
            })
            return {"status": "ABORTED"}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
@app.post("/api/evaluate-intent")
async def evaluate_intent_endpoint(
    url: str = Form(...),
    prompt: Optional[str] = Form(None)
):
    """
    Evaluates whether the user's natural language test prompt is actionable
    or unconstrained, providing dynamic scope options when ambiguous.
    """
    from agents.intent_disambiguator import IntentDisambiguator
    disambiguator = IntentDisambiguator()
    result = disambiguator.evaluate_intent(prompt or "", target_url=url)
    return {
        "status": result.status,
        "is_actionable": result.is_actionable,
        "intent_summary": result.intent_summary,
        "confidence": result.confidence,
        "suggested_scopes": result.suggested_scopes,
        "clarification_question": result.clarification_question,
    }


@app.get("/api/status")
async def get_status():
    if execution_state.get("status") == "RUNNING":
        return {k: v for k, v in execution_state.items() if k != "process"}
    
    qa_artifacts_dir = BASE_DIR / "qa-artifacts"
    if qa_artifacts_dir.exists():
        run_dirs = [d for d in qa_artifacts_dir.iterdir() if d.is_dir() and (d / "verdict.json").exists()]
        if run_dirs:
            latest_run = max(run_dirs, key=lambda d: d.stat().st_mtime)
            try:
                import json
                verdict = json.loads((latest_run / "verdict.json").read_text(encoding="utf-8"))
                counts = verdict.get("counts", {})
                exit_code = verdict.get("exit_code", 0)
                execution_state["run_id"] = latest_run.name
                execution_state["status"] = "COMPLETED" if exit_code == 0 else "FAILED"
                execution_state["exit_code"] = exit_code
                execution_state["verdict_counts"] = counts
                execution_state["current_phase"] = "MISSION_FINISHED"
                execution_state.setdefault("metrics", {})
                execution_state["metrics"]["tests_passed"] = counts.get("PASSED", 0)
                execution_state["metrics"]["tests_failed"] = counts.get("FAILED", 0) + counts.get("ERROR", 0) + counts.get("UNVERIFIED", 0)
            except Exception:
                pass
    return {k: v for k, v in execution_state.items() if k != "process"}


@app.get("/api/auth-status")
async def check_auth_status(url: str):
    from utils.naming import get_auth_state_path
    auth_file = get_auth_state_path(url)
    exists = auth_file.exists() and auth_file.stat().st_size > 50
    return {
        "authenticated": exists,
        "auth_path": str(auth_file) if exists else None,
        "size_bytes": auth_file.stat().st_size if exists else 0,
    }


@app.get("/api/telemetry")
async def get_telemetry():
    """
    Returns aggregate token counts, execution latency, real-time USD costs,
    and CI playback dollar savings.
    """
    from utils.telemetry import global_telemetry
    return global_telemetry.get_summary()



@app.get("/api/stream")
async def stream_logs():
    return StreamingResponse(
        sse_event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.api_route("/api/live-frame", methods=["GET", "HEAD"])
async def get_live_frame():
    """Serves the latest live visual frame captured from the running browser."""
    frame_path = OUTPUT_DIR / "live_frame.png"
    if frame_path.exists():
        try:
            content = frame_path.read_bytes()
            if len(content) > 0:
                from fastapi import Response
                return Response(
                    content=content,
                    media_type="image/png",
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache",
                        "Expires": "0"
                    }
                )
        except Exception:
            pass
    raise HTTPException(status_code=404, detail="No active browser session capturing frames.")


@app.get("/live", response_class=HTMLResponse)
async def view_live_tab():
    """Provides a standalone full-screen live visual tab that auto-updates with browser actions."""
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Sentinel — Live Visual Stream</title>
  <style>
    body { margin: 0; background: #0b0f19; color: #f8fafc; font-family: ui-sans-serif, system-ui, sans-serif; display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
    header { background: #111827; padding: 12px 24px; display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid #1f2937; }
    .status { display: flex; align-items: center; gap: 10px; font-size: 13px; font-weight: 700; letter-spacing: 0.05em; color: #10b981; }
    .dot { width: 10px; height: 10px; background: #10b981; border-radius: 50%; box-shadow: 0 0 12px #10b981; }
    .canvas-container { flex: 1; display: flex; align-items: center; justify-content: center; padding: 20px; box-sizing: border-box; background: radial-gradient(circle at center, #1e293b 0%, #0b0f19 100%); }
    img { max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 12px; box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.7); border: 1px solid #334155; }
  </style>
</head>
<body>
  <header>
    <div class="status"><div class="dot"></div> LIVE TESTING STREAM (SEPARATE TAB)</div>
    <div style="font-size: 12px; color: #94a3b8; font-family: monospace;">Sentinel Perception Engine • 1280x720 Viewport</div>
  </header>
  <div class="canvas-container">
    <img id="stream" src="/api/live-frame" alt="Live Browser View" onerror="this.src='/static/preview.png'" />
  </div>
  <script>
    setInterval(() => {
      document.getElementById('stream').src = '/api/live-frame?t=' + Date.now();
    }, 1200);
  </script>
</body>
</html>""")


@app.get("/api/report")
async def get_report_html():
    if not execution_state.get('run_id'):
        raise HTTPException(status_code=404, detail="No run report selected")
    return await get_run_report_html(execution_state['run_id'])


@app.get('/api/runs/{run_id}/report')
async def get_run_report_html(run_id: str):
    from engine.run_reports import read_run_report_html
    try:
        report = read_run_report_html(BASE_DIR / 'qa-artifacts', run_id)
        return HTMLResponse(report, headers={'Cache-Control': 'no-store'})
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(status_code=404, detail='Verified run report unavailable')


@app.get("/api/failure-artifacts")
async def get_failure_artifacts():
    """Lists recorded failure videos (.webm), traces (.zip), and screenshots (.png)."""
    artifacts = []
    if TEST_RESULTS_DIR.exists():
        for f in TEST_RESULTS_DIR.rglob("*"):
            if f.is_file() and f.suffix in (".webm", ".zip", ".png"):
                rel_path = f.relative_to(TEST_RESULTS_DIR).as_posix()
                artifacts.append({
                    "name": f.name,
                    "type": "video" if f.suffix == ".webm" else ("trace" if f.suffix == ".zip" else "screenshot"),
                    "url": f"/test-results/{rel_path}",
                    "size_bytes": f.stat().st_size
                })
    return JSONResponse({"artifacts": artifacts})


@app.get("/api/capability-graph")
async def get_capability_graph(module_slug: Optional[str] = None):
    """Returns deterministic capability graph nodes from SQLite."""
    try:
        from engine.db_state import get_state_db
        db = get_state_db()
        nodes = db.get_capability_nodes(module_slug=module_slug)
        return JSONResponse({"nodes": nodes, "total": len(nodes)})
    except Exception as exc:
        return JSONResponse({"nodes": [], "total": 0, "error": str(exc)})


@app.get("/api/telemetry-summary")
async def get_telemetry_summary():
    """Returns real-time analytical breakdown from SQLite."""
    try:
        from engine.db_state import get_state_db
        db = get_state_db()
        summary = db.get_telemetry_summary()
        return JSONResponse(summary)
    except Exception as exc:
        return JSONResponse({"error": str(exc)})


INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    if not INDEX_HTML_PATH.exists():
        raise HTTPException(status_code=404, detail="Dashboard index.html not found.")
    return HTMLResponse(INDEX_HTML_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("dashboard.server:app", host="0.0.0.0", port=8000, reload=True)
