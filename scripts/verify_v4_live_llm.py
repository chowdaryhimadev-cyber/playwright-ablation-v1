"""First Real Live-LLM Smoke Proof for v4 Scoped TAO Engine (ZERO screenshots, ZERO scripted deciders).

Gives ONLY a plain-English unquoted goal to `plan_contract_from_goal(...)`, runs `LLMTAODecider` live
against `_StatefulSQLiteApp`, emits idiomatic Playwright TypeScript, validates AST, runs Live Playwright
Run 1 & Run 2 back-to-back without DB wipe, and runs frozen `playwright-ablation-gate --per-action`.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import async_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from agents.explorer_v2.tao_runner import LLMTAODecider, TAORunner
from agents.planner_v4 import plan_contract_from_goal
from tests.test_v4_tao_e2e import _StatefulSQLiteApp
from utils import llm_client
from utils.v4_contract_compiler import audit_v4_contract_coverage
from utils.v4_idiomatic_emitter import emit_and_validate_v4_idiomatic
from validators.standalone_ablation_gate import run_standalone_ablation_gate

PLAIN_ENGLISH_GOAL = (
    "Try logging in with username demo and a wrong password, confirm an invalid credentials error appears, "
    "then sign in with the valid password, open the plus menu to create a new project, close the item, "
    "reload the page, and confirm it remains closed."
)


class _DemoStatefulApp(_StatefulSQLiteApp):
    """Same local SQLite fixture accepting username 'demo' (matching the plain-English goal)."""

    def _make_handler(self):
        base_handler = super()._make_handler()
        app = self

        class _DemoHandler(base_handler):
            def do_POST(self) -> None:
                from urllib.parse import parse_qs, urlsplit

                if urlsplit(self.path).path == "/login":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw_body = self.rfile.read(length) if length > 0 else b""
                    form = parse_qs(raw_body.decode("utf-8", errors="replace"))
                    user = (form.get("username") or [""])[0]
                    pw = (form.get("password") or [""])[0]
                    if user in ("demo", "operator") and pw == "ValidPass123!":
                        self.send_response(303)
                        self.send_header("Set-Cookie", "sid=valid_session; Path=/")
                        self.send_header("Location", "/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self._send_html(200, self._render_login(error="Invalid credentials"))
                    return
                super().do_POST()

        return _DemoHandler


def _detect_configured_model() -> str:
    for env_key in ("OPENROUTER_MODEL", "GEMINI_MODEL", "GROQ_MODEL", "LLM_MODEL"):
        val = (os.getenv(env_key) or "").strip()
        if val:
            return f"{env_key}={val}"
    if os.getenv("OPENROUTER_API_KEY"):
        return "openrouter(default)"
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return "gemini(default)"
    if os.getenv("GROQ_API_KEY"):
        return "groq(default)"
    return "unconfigured"


async def main() -> int:
    has_key = any(
        (os.getenv(k) or "").strip()
        for k in ("OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY")
    )
    if not has_key:
        print(json.dumps({"skipped": True, "reason": "No LLM API key configured in environment."}, indent=2))
        return 0

    t0 = time.monotonic()
    llm_calls = {"planner": 0, "tao": 0}

    def _planner_llm(prompt: str) -> str:
        llm_calls["planner"] += 1
        return llm_client.call_llm(prompt)

    def _tao_llm(prompt: str) -> str:
        llm_calls["tao"] += 1
        return llm_client.call_llm(prompt)

    report: dict = {
        "model_config": _detect_configured_model(),
        "goal": PLAIN_ENGLISH_GOAL,
        "llm_calls": llm_calls,
    }

    with tempfile.TemporaryDirectory() as td:
        app = _DemoStatefulApp(Path(td) / "live_llm.db")
        try:
            # 1. Plan TestContract ONCE upfront from plain English
            contract = plan_contract_from_goal(
                PLAIN_ENGLISH_GOAL,
                f"{app.base_url}/login",
                llm_callable=_planner_llm,
            )
            report["planned_contract_id"] = contract.contract_id
            report["planned_subgoals_count"] = len(contract.subgoals)
            report["planned_subgoals"] = [
                {
                    "id": sg.id,
                    "kind": sg.kind,
                    "intent": sg.intent,
                    "postconditions": [pc.id + ":" + pc.kind for pc in sg.postconditions],
                }
                for sg in contract.subgoals
            ]

            # 2. Execute Scoped TAO Runner live with LLMTAODecider (ZERO screenshots!)
            env_vals = {
                "TEST_PASSWORD": "ValidPass123!",
                "TEST_INVALID_PASSWORD": "WrongPassword999!",
            }
            runner = TAORunner(decider=LLMTAODecider(llm_callable=_tao_llm), env_values=env_vals, quiet_ms=150)
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                context = await browser.new_context(viewport={"width": 1280, "height": 720})
                page = await context.new_page()
                try:
                    trace = await runner.run(page, contract)
                finally:
                    await context.close()
                    await browser.close()

            report["tao_all_passed"] = trace.all_passed
            report["tao_failure_reason"] = trace.failure_reason
            report["tao_steps_executed"] = len(trace.steps)
            report["tao_subgoal_statuses"] = trace.subgoal_statuses
            report["tao_recoverable_errors"] = trace.recoverable_errors

            if not trace.all_passed:
                report["runtime_s"] = round(time.monotonic() - t0, 2)
                print(json.dumps(report, indent=2))
                return 1

            # 3. Emit idiomatic Playwright spec + AST validation + single-source audit
            out_dir = REPO_ROOT / "qa-artifacts" / "v4_live_llm_smoke" / "output"
            spec_path, ast_report = emit_and_validate_v4_idiomatic(trace, out_dir)
            spec_code = spec_path.read_text(encoding="utf-8")
            audit = audit_v4_contract_coverage(trace.contract, None, spec_code, baseline_contract=contract)
            report["spec_path"] = str(spec_path)
            report["ast_passed"] = ast_report["passed"]
            report["ast_stdout"] = ast_report["stdout"]
            report["contract_audit"] = audit

            if not ast_report["passed"] or not audit["passed"]:
                report["runtime_s"] = round(time.monotonic() - t0, 2)
                print(json.dumps(report, indent=2))
                return 1

            # 4. Reset DB once, run Live Playwright Run 1 & Run 2 back-to-back without DB wipe
            app.reset_db()
            pw_env = os.environ.copy()
            pw_env.pop("ABLATION_RUN_ID", None)
            pw_env.update(env_vals)
            pw_env["PLAYWRIGHT_BASE_URL"] = app.base_url
            pw_env["BASE_URL"] = app.base_url
            pw_env["QA_WORKSPACE_OUTPUT"] = str(out_dir)
            pw_env["NO_AUTH"] = "1"
            pw_env["USE_AUTH"] = "0"
            npx_bin = "npx.cmd" if os.name == "nt" else "npx"

            r1 = subprocess.run(
                [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
                cwd=str(REPO_ROOT),
                env=pw_env,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            r2 = subprocess.run(
                [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
                cwd=str(REPO_ROOT),
                env=pw_env,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            report["playwright_run1_rc"] = r1.returncode
            report["playwright_run2_rc"] = r2.returncode
            report["sqlite_rows_after_run2"] = app.query_projects()
            if r1.returncode != 0:
                report["run1_error"] = (r1.stdout + "\n" + r1.stderr)[-1200:]
            if r2.returncode != 0:
                report["run2_error"] = (r2.stdout + "\n" + r2.stderr)[-1200:]

            # 5. Frozen playwright-ablation-gate --per-action
            if r1.returncode == 0 and r2.returncode == 0:
                ablation = run_standalone_ablation_gate(
                    spec_path,
                    per_action=True,
                    max_mutations=12,
                    env_extra=env_vals,
                    base_url=app.base_url,
                    use_auth=False,
                    timeout_seconds=240,
                )
                report["ablation"] = {
                    "verdict": ablation.get("verdict"),
                    "score": ablation.get("post_hardening_score"),
                    "total_actions_recorded": ablation.get("total_actions_recorded"),
                    "mutants_run": ablation.get("mutants_run"),
                    "killed_count": ablation.get("killed_count"),
                    "survived_count": ablation.get("survived_count"),
                    "infra_count": ablation.get("infra_count"),
                    "ast_violations": ablation.get("ast_violations"),
                }

            report["runtime_s"] = round(time.monotonic() - t0, 2)
            print(json.dumps(report, indent=2))
            return 0 if (
                r1.returncode == 0
                and r2.returncode == 0
                and (report.get("ablation") or {}).get("verdict") == "KILLED"
            ) else 1
        finally:
            app.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
