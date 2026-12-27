"""
main_v5.py — Deterministic File-Based QA Pipeline Orchestrator v5
=================================================================
Protocol v5 Architecture:
- NO async pub-sub event buses or 50-item polling windows.
- File-based state machine driven exclusively by qa-artifacts/<module_slug>_handoff.json.
- 100% canonical naming and paths via utils.naming.
- Deterministic exit code: exit 0 ONLY with current-run evidence for all required suites.
"""
from __future__ import annotations
import shutil
import argparse
import asyncio
import json
import hashlib
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse
from uuid import uuid4
from dotenv import load_dotenv
load_dotenv()
sys.path.insert(0, str(Path(__file__).parent))
# Ensure optional custom Node.js directory is discoverable for validator scripts
_node_dir = os.environ.get("NODE_BIN_DIR", "").strip()
if _node_dir and os.path.isdir(_node_dir) and _node_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _node_dir + os.pathsep + os.environ.get("PATH", "")
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
from logger import StructuredLogger
from engine.verdict import ALL_SUITES, CheckResult, TerminalOutcome, aggregate_verdict
from schemas import (
    DiscoveryGap, DISCOVERY_MAPPING_VERSION, MappingConfidence, MAPPING_CONFIDENCE_THRESHOLD, ScenarioMap,
    LifecycleStatus,
    HandoffContract,
    JourneyGraphContract,
    AdversarialContract,
    VisualPerceptionContract,
    SelfHealingPRContract,
    FailureRootCause,
    TriageCategory,
    GeneratedFilesModel,
    GenerationBindingModel,
    AstValidationModel,
    TestExecutionResultsModel,
    TriageEntryModel,
    TriageAnalysisModel,
)
from utils.naming import (
    get_module_slug,
    get_domain_slug,
    get_handoff_path,
    get_pom_path,
    get_spec_path,
    get_auth_state_path,
)
from engine.run_workspace import RunWorkspace, artifact_path, workspace_scoped, subprocess_environment, current_workspace
log = StructuredLogger("Orchestrator_v5")


def _normalize_deferred_url(url: str | None) -> str:
    """Normalize URLs for deferred-workflow equality (strip # fragment, normalize case & trailing slash)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    netloc = (parsed.netloc or "").lower()
    path = (parsed.path or "").rstrip("/")
    query = parsed.query or ""
    if scheme and netloc:
        base = f"{scheme}://{netloc}{path}"
        return f"{base}?{query}" if query else base
    return raw.split("#", 1)[0].rstrip("/")


TIMEOUT_EXPLORER = 720   # per module; bounded long workflows plus observation/recovery
TIMEOUT_SURGEON  = 90    # per module
TIMEOUT_AUDITOR  = 600   # full suite batch
TIMEOUT_REPORTER = 60    # report generation
def validate_storage_state_file(path: str | Path) -> Path:
    """Validate that a Playwright storageState JSON file exists, is UTF-8 JSON, and has cookies or origins."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise ValueError(f"storageState file not found: {p}")
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid UTF-8 JSON in storageState file {p}: {exc}") from exc
    if not isinstance(data, dict) or ("cookies" not in data and "origins" not in data):
        raise ValueError(f"Invalid Playwright storageState schema in {p}: expected 'cookies' or 'origins' key")
    return p.resolve()


def parse_extra_http_headers(raw: str | Path) -> dict[str, str]:
    """Parse extra HTTP headers from an inline JSON object string or UTF-8 JSON file path."""
    if not isinstance(raw, (str, Path)):
        raise ValueError("extra_http_headers must be a JSON object string or file path")
    s = str(raw).strip()
    if not s:
        raise ValueError("extra_http_headers must not be empty")
    if s.startswith(("{", "[", '"')):
        try:
            data = json.loads(s)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in --extra-http-headers: {exc}") from exc
    else:
        p = Path(s)
        if p.exists() and p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Invalid UTF-8 JSON in --extra-http-headers file {p}: {exc}") from exc
        else:
            try:
                data = json.loads(s)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"--extra-http-headers is neither a valid JSON object nor an existing file: {s}"
                ) from exc
    if not isinstance(data, dict):
        raise ValueError("extra_http_headers must be a JSON object mapping header names to string values")
    cleaned: dict[str, str] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("extra_http_headers keys and values must all be strings")
        if not k.strip():
            raise ValueError("extra_http_headers header names must not be empty")
        if any(ch in k or ch in v for ch in ("\r", "\n", "\x00")):
            raise ValueError("CR/LF/NUL characters are not allowed in extra_http_headers")
        cleaned[k] = v
    return cleaned


class PipelineOrchestratorV5:
    """
    Deterministic file-based pipeline controller managing lifecycle transitions
    across Perception, Synthesis, Runtime Execution, and Compliance Reporting.
    """
    def __init__(
        self,
        prd_path: Optional[str],
        base_url: str,
        concurrency: int = 1,
        use_auth: bool = True,
        headless: bool = True,
        force_codegen: bool = False,
        required_suites: Optional[List[str]] = None,
        run_id: Optional[str] = None,
        workflow: Optional[str] = None,
        diff_obligations: Optional[List[dict]] = None,
        verify_ablation: bool = False,
        storage_state_path: Optional[str | Path] = None,
        run_id_prefix: Optional[str] = None,
        setup_cmd: Optional[str] = None,
        teardown_cmd: Optional[str] = None,
        reset_state_cmd: Optional[str] = None,
        seed_cmd: Optional[str] = None,
        seed_timeout: int = 120,
        ablation_mode: str = "coarse",
        max_mutations: Optional[int] = None,
        ablation_workers: int = 1,
        serialize_hooks: bool = False,
        pr_diff_base: Optional[str] = None,
        pr_diff_files: Optional[List[str]] = None,
        flaky_retries: int = 0,
        quarantine_file: Optional[str] = "qa-artifacts/quarantine.json",
        report_md: Optional[str] = None,
        report_junit: Optional[str] = None,
        report_sarif: Optional[str] = None,
        max_wall_seconds: Optional[float] = None,
        max_llm_tokens: Optional[int] = None,
        min_mutation_score: Optional[float] = None,
        extra_http_headers: Optional[dict[str, str]] = None,
        fail_on_app_bugs: bool = False,
    ):
        if (prd_path is None) == (workflow is None):
            raise ValueError('Provide exactly one PRD path or workflow')
        if workflow is not None and (not workflow.strip() or len(workflow.encode('utf-8')) > 65536):
            raise ValueError('Workflow must contain text and fit within 64KB UTF-8')
        self.workflow = workflow
        self.diff_obligations = diff_obligations or []
        self.base_url    = self._normalize_url(base_url)
        self.concurrency = max(1, concurrency)
        self.use_auth    = use_auth
        self.headless    = headless
        self.force_codegen = force_codegen
        self.verify_ablation = verify_ablation
        if storage_state_path is not None and not use_auth:
            raise ValueError("--no-auth and --storage-state are mutually exclusive")
        self.storage_state_path: Optional[Path] = (
            validate_storage_state_file(storage_state_path) if storage_state_path is not None else None
        )
        self.extra_http_headers: Optional[dict[str, str]] = None
        if extra_http_headers is not None:
            if isinstance(extra_http_headers, (str, Path)):
                self.extra_http_headers = parse_extra_http_headers(extra_http_headers)
            elif isinstance(extra_http_headers, dict):
                cleaned_hdrs: dict[str, str] = {}
                for hk, hv in extra_http_headers.items():
                    if not isinstance(hk, str) or not isinstance(hv, str) or not hk.strip():
                        raise ValueError("extra_http_headers keys and values must be non-empty strings")
                    if any(ch in hk or ch in hv for ch in ("\r", "\n", "\x00")):
                        raise ValueError("CR/LF/NUL characters are not allowed in extra_http_headers")
                    cleaned_hdrs[hk] = hv
                self.extra_http_headers = cleaned_hdrs
            else:
                raise ValueError("extra_http_headers must be a dict[str, str]")
        self.run_id_prefix = run_id_prefix or f"ablation-{int(time.time() * 1000)}-{uuid4().hex[:4]}"
        self.setup_cmd = setup_cmd
        self.teardown_cmd = teardown_cmd
        self.reset_state_cmd = (reset_state_cmd or os.getenv("QA_RESET_STATE_CMD") or "").strip() or None
        self.seed_cmd = seed_cmd
        self.seed_timeout = max(1, int(seed_timeout))
        if self.storage_state_path is not None:
            os.environ["QA_STORAGE_STATE"] = str(self.storage_state_path)
        if ablation_workers < 1:
            raise ValueError("--ablation-workers must be >= 1")
        if min_mutation_score is not None and not (0.0 <= float(min_mutation_score) <= 1.0):
            raise ValueError("--min-mutation-score must be between 0.0 and 1.0")
        self.ablation_mode = ablation_mode
        self.max_mutations = max_mutations
        self.ablation_workers = int(ablation_workers)
        self.serialize_hooks = bool(serialize_hooks)
        self.pr_diff_base = pr_diff_base
        self.pr_diff_files = list(pr_diff_files or [])
        self.flaky_retries = max(0, int(flaky_retries))
        self.quarantine_file = quarantine_file
        self.report_md = report_md
        self.report_junit = report_junit
        self.report_sarif = report_sarif
        self.min_mutation_score = min_mutation_score
        self.fail_on_app_bugs = bool(fail_on_app_bugs)
        self._runtime_bug_audits: dict[str, dict] = {}
        from validators.run_budget import RunBudgetTracker
        self.budget_tracker = RunBudgetTracker(
            max_wall_seconds=max_wall_seconds,
            max_llm_tokens=max_llm_tokens,
            max_mutations=max_mutations,
        )
        self.pr_diff_filter_result: Optional[dict] = None
        if run_id is not None and not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("Run ID must be canonical 32-character lowercase hex")
        self.run_id = run_id or uuid4().hex
        self.run_artifacts = (Path("qa-artifacts") / self.run_id).resolve()
        self.prd_path = (self.run_artifacts / 'input' / 'workflow.txt') if workflow is not None else Path(prd_path)
        if run_id is not None and self.run_artifacts.exists():
            raise ValueError("Fresh runs cannot reuse an existing run ID")
        self.required_suites = tuple(ALL_SUITES if required_suites is None else required_suites)
        if not self.required_suites or set(self.required_suites) - set(ALL_SUITES):
            raise ValueError("Select at least one known required suite")
        self.check_results: List[CheckResult] = []
        self.required_cleanup_checks: List[str] = []
        self._executed_results = {}
        self._cleanup_plans = {}
        self.verdict = None
        self._pipeline_error = ""
        self._auth_blocked = False
        self.discovery_gaps = []
        # Domain-isolated auth storage state
        self.domain_slug = get_domain_slug(self.base_url)
        self.auth_seed = get_auth_state_path(self.base_url)
        self.auth_file = self.run_artifacts / "playwright" / ".auth" / self.auth_seed.name
        self._cancelled  = False
        self._start_time = time.monotonic()
        # Discovered modules and active contracts
        self.discovered_modules: List[str] = []
        self.contracts: Dict[str, HandoffContract] = {}
        self.journey_contracts: Dict[str, JourneyGraphContract] = {}
        self.adversarial_contracts: Dict[str, AdversarialContract] = {}
        self.visual_contracts: Dict[str, VisualPerceptionContract] = {}
        self.pr_contracts: Dict[str, SelfHealingPRContract] = {}
    @property
    def workspace(self) -> RunWorkspace:
        return RunWorkspace(self.run_id, self.base_url, self.run_artifacts)
    def _normalize_url(self, url: str) -> str:
        url = url.strip()
        if not url.startswith("http://") and not url.startswith("https://"):
            url = f"https://{url}"
        return url.rstrip("/")
    def _effective_storage_state_path(self) -> Optional[Path]:
        if not getattr(self, "use_auth", False):
            return None
        ss_path = getattr(self, "storage_state_path", None)
        auth_file = getattr(self, "auth_file", None)
        if ss_path is not None:
            return auth_file if (auth_file is not None and auth_file.is_file()) else ss_path
        if auth_file is not None and auth_file.is_file() and auth_file.stat().st_size > 2:
            return auth_file
        return None
    def _register_signals(self):
        def _handle(sig, frame):
            log.warning("signal_received", signal=sig)
            self._cancelled = True
        signal.signal(signal.SIGINT,  _handle)
        signal.signal(signal.SIGTERM, _handle)
    # ── Preflight Sandbox & Artifact Cleanliness ─────────────────────────────
    @workspace_scoped
    def _clean_stale_artifacts(self):
        """Prepare this run without deleting or mutating another run's state."""
        self.workspace.prepare()
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.auth_file.exists() and self.auth_seed.exists():
            import shutil
            shutil.copyfile(self.auth_seed, self.auth_file)
    def _stage_workflow_input(self):
        """Keep the supplied intent verbatim and isolated from other runs."""
        if self.workflow is None:
            return
        target = self.workspace.owned(self.prd_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x', encoding='utf-8', newline='') as stream:
            stream.write(self.workflow)
    # ── Preflight Auth Validation ────────────────────────────────────────────
    @workspace_scoped
    async def _validate_auth_before_pipeline(self) -> bool:
        """
        Validates or prepares domain-isolated authentication state before pipeline begins.
        Employs VIP Pass automated background handshake engine before falling back.
        """
        if not self.use_auth:
            return True
        if self.storage_state_path is not None:
            self.auth_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.storage_state_path, self.auth_file)
            log.info("auth_storage_state_loaded", path=str(self.storage_state_path), dest=str(self.auth_file))
            return True
        from agents.auth_handshake import AuthHandshakeEngine
        engine = AuthHandshakeEngine(
            base_url=self.base_url,
            auth_state_path=self.auth_file,
            headless=self.headless,
        )
        # 1. Fast disk & live verification of existing session
        has_tokens, c_count, o_count = engine.has_cached_session_indicators()
        if has_tokens:
            is_valid = await engine.verify_session_live()
            if is_valid:
                log.info("auth_preflight_valid", path=str(self.auth_file), cookies=c_count, origins=o_count)
                return True
            else:
                log.warning("auth_preflight_cached_session_invalid", path=str(self.auth_file))
        email = os.getenv("TEST_EMAIL") or os.getenv("TEST_USERNAME")
        password = os.getenv("TEST_PASSWORD")
        if not email or not password:
            try:
                from playwright.async_api import async_playwright
                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=self.headless)
                    ctx_kwargs = {"extra_http_headers": self.extra_http_headers} if getattr(self, "extra_http_headers", None) else {}
                    ctx = await b.new_context(**ctx_kwargs)
                    pg = await ctx.new_page()
                    resp = await pg.goto(self.base_url, timeout=15000)
                    has_pw = await pg.locator('input[type="password"]').first.is_visible(timeout=3000)
                    await b.close()
                    if resp and 200 <= resp.status < 400 and not has_pw:
                        log.info("auth_not_required_public_app", url=self.base_url)
                        self.use_auth = False
                        return True
            except Exception as _e:
                log.warning("public_app_probe_failed", error=str(_e))
            log.warning("auth_credentials_missing", msg="Authentication requested but credentials or a verified session are unavailable")
            return False
        log.info("auth_preflight_handshake_initiating", domain=self.domain_slug)
        # 2. Automated VIP Pass Handshake (Direct API or Stealth Headless Browser)
        handshake_res = await engine.execute_handshake(email=email, password=password, force_refresh=True)
        if handshake_res.success:
            log.info(
                "auth_handshake_succeeded",
                method=handshake_res.method,
                path=str(self.auth_file),
                cookies=handshake_res.cookie_count,
            )
            return True
        log.warning("auth_handshake_fallback_attempt", error=handshake_res.error)
        # 3. Fallback: Attempt Playwright setup project
        cmd = ["npx.cmd" if sys.platform == "win32" else "npx", "playwright", "test", "--config=playwright.config.ts", "--project=setup"]
        env = subprocess_environment()
        env["AUTH_STATE_PATH"] = str(self.auth_file.resolve())
        if getattr(self, "extra_http_headers", None):
            env["EXTRA_HTTP_HEADERS"] = json.dumps(self.extra_http_headers)
        try:
            from engine.managed_process import run_managed
            returncode, _ = await run_managed(cmd, env=env, timeout=90)
            if (returncode == 0 and self.auth_file.exists() and self.auth_file.stat().st_size > 10
                    and await engine.verify_session_live()):
                log.info("auth_setup_project_succeeded", path=str(self.auth_file))
                return True
        except Exception as e:
            log.warning("auth_setup_project_failed", error_type=type(e).__name__)
        # 4. Fallback: MCP Bridge dynamic force_login
        try:
            from agents.mcp_bridge import PlaywrightMCPBridge
            bridge = PlaywrightMCPBridge(
                base_url=self.base_url,
                auth_path=self.auth_file,
                use_auth=False,
                headless=self.headless,
                extra_http_headers=getattr(self, "extra_http_headers", None),
            )
            try:
                await bridge.connect()
                await bridge.force_login(self.base_url)
            finally:
                await bridge.disconnect()
            if (self.auth_file.exists() and self.auth_file.stat().st_size > 10
                    and await engine.verify_session_live()):
                log.info("auth_dynamic_login_succeeded", path=str(self.auth_file))
                return True
        except Exception as e:
            log.error("auth_dynamic_login_failed", error=str(e))
        log.error(
            "auth_preflight_failed",
            msg=(
                f"Gated application '{self.base_url}' requires authentication, but no valid session "
                f"or credentials could establish '{self.auth_file}'. Pipeline aborted per Enterprise Protocol."
            ),
        )
        return False
    # ── Phase 1: Route Discovery & Handoff Initialization ────────────────────
    @workspace_scoped
    async def _phase_discovery(self) -> bool:
        """
        Discovers modules from PRD (or cache) and initializes qa-artifacts/<module_slug>_handoff.json.
        """
        log.info("phase_start", phase="DISCOVERY", prd=str(self.prd_path))
        self.discovered_modules = []
        self.discovery_gaps = []
        self.contracts.clear()
        gap_path = artifact_path("qa-artifacts/discovery_gap_report.json")
        gap_path.unlink(missing_ok=True)
        def report_gap(reason: str) -> bool:
            report = {
                "type": "GAP_REPORT",
                "stage": "DISCOVERY",
                "status": "BLOCKED",
                "reason": reason,
                "prd_path": str(self.prd_path),
                "target_url": self.base_url,
                "failed_at": datetime.now(timezone.utc).isoformat(),
                "error_log": "Requirements could not be mapped to application modules.",
            }
            gap_path.parent.mkdir(parents=True, exist_ok=True)
            gap_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
            log.error("GAP_REPORT", **report)
            return False
        if not self.prd_path.exists():
            return report_gap("PRD_NOT_FOUND")
        from agents.analyst_v2 import AnalystAgent
        from engine.event_stream import EventStream
        analyst = AnalystAgent(event_stream=EventStream(), use_auth=self.use_auth)
        try:
            if self.workflow:
                analyst.plan_workflow(self.workflow, self.base_url, str(self.prd_path))
            else:
                await analyst.process_srs(str(self.prd_path), self.base_url)
        except Exception as exc:
            log.warning("analyst_process_error", error=str(exc))
        # Read discovered scenarios from cache or analyst
        cache_path = artifact_path("output/prd_cache.json")
        scenarios = []
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                import hashlib
                prd_hash = hashlib.sha256(self.prd_path.read_bytes()).hexdigest()
                if (cached.get("hash") == prd_hash and cached.get("target_url") == self.base_url
                        and cached.get("mapping_version") == DISCOVERY_MAPPING_VERSION
                        and cached.get("auth_mode") is self.use_auth):
                    raw_gaps = cached.get("unverified_scenarios")
                    if not isinstance(raw_gaps, list):
                        return report_gap("INVALID_MAPPING_GAP_RECORDS")
                    self.discovery_gaps = [DiscoveryGap.model_validate(gap) for gap in raw_gaps]
                    scenarios = cached.get("scenarios", [])
                else:
                    log.info("prd_cache_mismatch_ignoring", cached=cached.get("hash", "")[:12], current=prd_hash[:12])
            except Exception as e:
                log.error("cache_read_error", error=str(e))
        if not isinstance(scenarios, list) or not scenarios:
            return report_gap("NO_MAPPED_REQUIREMENTS")
        if any(
            not isinstance(s, dict)
            or not isinstance(s.get("module"), str)
            or not s["module"].strip()
            or not isinstance(s.get("steps", []), list)
            or any(not isinstance(step, str) for step in s.get("steps", []))
            for s in scenarios
        ):
            return report_gap("INVALID_SCENARIO_MAPPING")
        from pydantic import TypeAdapter, ValidationError
        confidence_adapter = TypeAdapter(MappingConfidence)
        for scenario in scenarios:
            try:
                confidence = confidence_adapter.validate_python(scenario.get("confidence", 0.0))
            except ValidationError:
                return report_gap("INVALID_CACHE_MAPPING_CONFIDENCE")
            deferred = scenario.get("exploration_mode") == "deferred_workflow"
            if deferred and (not self.workflow or _normalize_deferred_url(scenario.get("module")) != _normalize_deferred_url(self.base_url)
                    or scenario.get("deferred_obligations") != [self.workflow]
                    or len(scenarios) != 1):
                return report_gap("INVALID_DEFERRED_WORKFLOW")
            if not deferred and confidence < MAPPING_CONFIDENCE_THRESHOLD:
                return report_gap("UNVERIFIED_CACHE_MAPPING_CONFIDENCE")
        try:
            scenarios = [ScenarioMap.model_validate(scenario).model_dump(mode="json") for scenario in scenarios]
        except ValidationError:
            return report_gap("INVALID_SCENARIO_CONTRACT")
        slug_owners = {}
        mapped_modules = set()
        for scenario in scenarios:
            module = scenario["module"]
            if module in mapped_modules:
                return report_gap("DUPLICATE_MODULE_MAPPING")
            mapped_modules.add(module)
            slug = get_module_slug(module)
            previous = slug_owners.setdefault(slug, module)
            if previous != module:
                return report_gap("MODULE_ARTIFACT_COLLISION")
        self.discovered_modules = []
        for s in scenarios:
            module = s.get("module")
            if not module or module in self.discovered_modules:
                continue
            self.discovered_modules.append(module)
            slug = get_module_slug(module)
            # Load existing contract if available, else initialize
            contract = HandoffContract.load(module)
            if contract and (contract.module != module or not contract.target_url or contract.target_url != self.base_url or self.force_codegen):
                log.info("contract_target_mismatch_resetting", module=module, old_url=contract.target_url, new_url=self.base_url)
                contract = None
            if not contract:
                contract = HandoffContract(
                    module=module,
                    module_slug=slug,
                    status=LifecycleStatus.UNEXPLORED,
                    steps=s.get("steps", []),
                    target_url=self.base_url,
                )
                if s.get("exploration_mode") == "deferred_workflow":
                    contract.dom_observation = {"exploration_mode": "deferred_workflow",
                        "deferred_obligations": s["deferred_obligations"]}
                contract.save()
            self.contracts[module] = contract
        log.info("phase_done", phase="DISCOVERY", modules=len(self.discovered_modules))
        return len(self.discovered_modules) > 0
    # ── Phase 2: Perception / FlowExplorer ───────────────────────────────────
    @workspace_scoped
    async def _phase_explorer(self) -> None:
        """
        Runs FlowExplorer on all un-explored modules.
        Updates qa-artifacts/<module_slug>_handoff.json with live DOM observations and semantic locators.
        """
        log.info("phase_start", phase="EXPLORER", modules=len(self.discovered_modules))
        from agents.flow_explorer import FlowExplorer
        sem = asyncio.Semaphore(self.concurrency)
        async def _explore_one(module: str) -> None:
            if self._cancelled:
                return
            contract = self.contracts.get(module) or HandoffContract.load(module)
            if not contract:
                return
            # Check if exploration is already complete and cached for the exact same target_url
            has_network_obs = bool(contract.dom_observation and "network_endpoints" in contract.dom_observation)
            if contract.status != LifecycleStatus.UNEXPLORED and contract.stable_locators and contract.target_url == self.base_url and has_network_obs:
                log.info("explorer_cache_hit", module=module, stable=len(contract.stable_locators))
                if contract.status == LifecycleStatus.FAILED:
                    contract.status = LifecycleStatus.EXPLORED
                    contract.save()
                return
            async with sem:
                eff_ss = self._effective_storage_state_path()
                explorer = FlowExplorer(
                    self.base_url,
                    use_auth=self.use_auth,
                    headless=self.headless,
                    storage_state_path=str(eff_ss) if eff_ss is not None else None,
                    extra_http_headers=getattr(self, "extra_http_headers", None),
                )
                try:
                    result = await asyncio.wait_for(
                        (explorer.explore_workflow(module, self.workflow)
                         if contract.dom_observation.get("exploration_mode") == "deferred_workflow"
                         else explorer.explore(module, "\n".join(contract.steps))),
                        timeout=TIMEOUT_EXPLORER,
                    )
                    if self.use_auth and not self.auth_file.exists() and self.auth_seed.is_file():
                        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(self.auth_seed, self.auth_file)
                    contract.target_url        = self.base_url
                    contract.stable_locators   = result.get("stable_locators", [])
                    contract.moderate_locators = result.get("moderate_locators", [])
                    contract.dom_observation   = result.get("dom_observation", {})
                    contract.full_ax_snapshot  = result.get("full_ax_snapshot", "")
                    contract.steps             = result.get("steps") or contract.steps
                    contract.interactive_flows = result.get("interactive_flows", [])
                    contract.multi_state_snapshots = result.get("multi_state_snapshots", {})
                    contract.precondition_actions = result.get("precondition_actions", [])
                    contract.active_modal_detected = result.get("active_modal_detected", False)
                    contract.status            = LifecycleStatus.EXPLORED
                    # A module is only blocked if exploration found literally zero locators and no snapshots
                    is_gap = result.get("partial", False) and len(contract.stable_locators) == 0 and not result.get("multi_state_snapshots")
                    contract.explore.status    = "complete" if not is_gap else "blocked"
                    contract.explore.retry_count = 0
                    if is_gap and "accessibility_gap" in result:
                        contract.accessibility_gap = result["accessibility_gap"]
                        if "triage_entry" in result:
                            contract.triage_queue.append(result["triage_entry"])
                    contract.save()
                    self.contracts[module] = contract
                except Exception as exc:
                    if isinstance(exc, asyncio.TimeoutError):
                        exc = TimeoutError(f"Exploration exceeded {TIMEOUT_EXPLORER}s before producing a complete handoff")
                    if contract.dom_observation.get("exploration_mode") == "deferred_workflow":
                        contract.status = LifecycleStatus.FAILED
                        contract.explore.status = "blocked"
                        contract.explore.error_log = str(exc)
                        contract.explore.failed_at = datetime.now(timezone.utc).isoformat()
                        contract.save()
                        log.error("continuous_workflow_exploration_failed", module=module, error=str(exc))
                        return
                    # ── Phase 4: Hugging Face smolagents Live Browser Operator Recovery ──
                    try:
                        from agents.smolagents_operator import SmolagentsBrowserOperator
                        operator = SmolagentsBrowserOperator(self.base_url, headless=self.headless)
                        op_result = await operator.explore_module(module, f"Autonomously explore and discover {module}")
                        if op_result.get("discovered_locators"):
                            contract.stable_locators = op_result["discovered_locators"]
                            contract.status = LifecycleStatus.EXPLORED
                            contract.explore.status = "complete"
                            contract.save()
                            self.contracts[module] = contract
                            log.info("smolagents_recovery_success", module=module, locators=len(contract.stable_locators))
                            return
                    except Exception as _op_err:
                        log.warning("smolagents_recovery_skipped", module=module, error=str(_op_err))
                    # ───────────────────────────────────────────────────────────────────
                    log.error("explorer_failed", module=module, error=str(exc))
                    contract.record_failure("explore", TriageCategory.LOCATOR_BREAK, str(exc))
                    contract.save()
                    self.contracts[module] = contract
        await asyncio.gather(*[_explore_one(m) for m in self.discovered_modules], return_exceptions=True)
        log.info("phase_done", phase="EXPLORER")
        if self.reset_state_cmd:
            from validators.action_ablation import run_lifecycle_hook
            _rst_proc = run_lifecycle_hook(self.reset_state_cmd, env=os.environ.copy(), cwd=Path.cwd())
            if _rst_proc.returncode != 0:
                raise RuntimeError(f"reset_state_cmd failed after EXPLORER ({_rst_proc.returncode}): {_rst_proc.stderr}")
            log.info("reset_state_cmd_completed", phase="POST_EXPLORER")
    # ── Phase 2b: Hybrid API Fixtures & Data Teardown Synthesis ──────────────
    @workspace_scoped
    async def _phase_api_fixtures(self) -> None:
        """
        Discovers API endpoints conditionally based on verified OpenAPI / Swagger specifications.
        - If OpenAPI spec exists: generates API fixtures (output/fixtures/api_fixtures.ts) & hybrid specs.
        - If NO OpenAPI spec exists: suppresses all hallucinated API endpoints and falls back to clean UI mode.
        """
        log.info("phase_start", phase="API_FIXTURES")
        from agents.api_fixture_generator import ApiFixtureGenerator, find_workspace_openapi_spec
        generator = ApiFixtureGenerator(base_url=self.base_url)
        all_fixtures = []
        openapi_file = find_workspace_openapi_spec()
        if openapi_file:
            log.info("openapi_spec_detected", spec=str(openapi_file))
            try:
                spec_data = generator.load_openapi_spec(openapi_file)
                fixtures = generator.extract_fixtures_from_openapi(spec_data)
                all_fixtures.extend(fixtures)
            except Exception as e:
                log.warning("openapi_parse_failed", error=str(e))
            # Only ingest test_data_lifecycle.json if verified OpenAPI spec validates backend
            lifecycle_file = Path(os.getenv("DATA_LIFECYCLE_FILE", "test_data_lifecycle.json"))
            if lifecycle_file.exists():
                lifecycle_fixtures = generator.extract_fixtures_from_lifecycle(lifecycle_file, enforce_openapi=True)
                all_fixtures.extend(lifecycle_fixtures)
            # Harvest live network endpoints captured during exploration
            for m in self.discovered_modules:
                contract = self.contracts.get(m) or HandoffContract.load(m)
                if contract and contract.dom_observation:
                    net_endpoints = contract.dom_observation.get("network_endpoints", [])
                    if net_endpoints:
                        net_fixtures = generator.extract_fixtures_from_network(net_endpoints)
                        all_fixtures.extend(net_fixtures)
            # Deduplicate fixtures by fixture_id
            unique_fixtures = {}
            for f in all_fixtures:
                if f.fixture_id not in unique_fixtures:
                    unique_fixtures[f.fixture_id] = f
            all_fixtures = list(unique_fixtures.values())
            # Generate output/fixtures/api_fixtures.ts and standalone hybrid specs
            generator.generate_fixtures_helper(all_fixtures)
            for f in all_fixtures:
                generator.generate_fixture_test_spec(f)
            for m in self.discovered_modules:
                contract = self.contracts.get(m) or HandoffContract.load(m)
                if contract:
                    # Preserve explicit workflow bindings; names and routes do not
                    # establish that a UI flow requires a particular API fixture.
                    bound_ids = {fixture.fixture_id for fixture in contract.api_fixtures}
                    matched = [fixture for fixture in all_fixtures if fixture.fixture_id in bound_ids]
                    if matched:
                        generator.attach_fixtures_to_contract(contract, matched)
                        self.contracts[m] = contract
                    elif all_fixtures:
                        log.info("fixture_binding_gap", module=m,
                                 reason="Workflow has no explicit resource lifecycle binding")
            log.info("phase_done", phase="API_FIXTURES", count=len(all_fixtures))
        else:
            log.info("phase_done", phase="API_FIXTURES", note="No OpenAPI spec found; suppressing API fixtures and activating clean UI fallback mode")
            # Clear/suppress any stale api_fixtures and teardown_hooks from contracts
            for m in self.discovered_modules:
                contract = self.contracts.get(m) or HandoffContract.load(m)
                if contract and (contract.api_fixtures or contract.teardown_hooks):
                    contract.api_fixtures = []
                    contract.teardown_hooks = []
                    contract.save()
                    self.contracts[m] = contract
            # Generate clean UI lifecycle fallback fixture
            generator.generate_ui_fallback_fixture()
    # ── Phase 3: Codegen / Surgeon & AST Gatekeeper ──────────────────────────
    def _generation_scenario(self, contract, module, requirements) -> dict:
        eff_ss = self._effective_storage_state_path()
        return {
            "module": module,
            "locators": contract.stable_locators + contract.moderate_locators,
            "steps": contract.steps,
            "full_ax_snapshot": contract.full_ax_snapshot,
            "multi_state_snapshots": contract.multi_state_snapshots,
            "workflow_observations": contract.dom_observation.get("workflow_observations", {}),
            "dom_observation": contract.dom_observation,
            "requirements": requirements,
            "supplied_intent": getattr(self, "workflow", None) or "",
            "storage_state_path": str(eff_ss) if eff_ss is not None else None,
            "test_plan": {
                "instructions": "Generate EXACTLY one test block for each requirement listed below. DO NOT group them into a single test.",
                "tests_to_generate": [f"Test for {record['req_id']}: {record['description']}" for record in requirements],
            },
            "api_fixtures": [fixture.model_dump(mode="json") for fixture in contract.api_fixtures],
            "precondition_actions": contract.precondition_actions or [],
            "prerequisite_actions": contract.prerequisite_actions or [],
            "active_modal_detected": contract.active_modal_detected,
        }
    def _generation_fingerprint(self, scenario: dict) -> str:
        payload = {"target_url": self.base_url, "auth_mode": self.use_auth, "scenario": scenario,
                   "review_policy": self._generation_policy_hashes()}
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
    @staticmethod
    def _generation_policy_hashes() -> dict:
        root = Path(__file__).resolve().parent
        policies = ("validators/ast_validator.js", "validators/assertion_manifest.js",
                    "utils/assertion_policy.py", "agents/judge_agent.py",
                    "agents/surgeon_unified.py", "utils/trace_compiler.py",
                    "utils/trace_numeric_plan.py", "utils/observed_label_codegen.py",
                    "utils/base_pom_templates.py")
        return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in policies}
    @workspace_scoped
    async def _phase_surgeon(self) -> bool:
        """
        Surgeon synthesizes POM and specs for EXPLORED modules.
        Strictly gated by AST Gatekeeper. Updates handoff contracts to GENERATED.
        """
        log.info("phase_start", phase="SURGEON")
        from agents.surgeon_unified import SurgeonAgent
        input_fingerprints = {}
        generation_inputs = {}
        def accepted(contract, module, require_binding=True):
            if (not contract or contract.status not in (LifecycleStatus.GENERATED, LifecycleStatus.PASSED)
                    or contract.implement.status != "complete" or not contract.ast_validation
                    or not contract.ast_validation.passed or contract.ast_validation.exit_code != 0
                    or not contract.generated_files):
                return False
            try:
                paths = ((get_pom_path(module), contract.generated_files.pom_file),
                         (get_spec_path(module), contract.generated_files.spec_file))
                valid_files = all(expected.resolve() == Path(recorded).resolve()
                           and expected.is_file() and expected.stat().st_size > 0
                           for expected, recorded in paths)
                if not valid_files:
                    return False
                if not require_binding:
                    return True
                binding = contract.generation_binding
                return (binding is not None and binding.input_sha256 == input_fingerprints.get(module)
                        and binding.pom_sha256 == hashlib.sha256(paths[0][0].read_bytes()).hexdigest()
                        and binding.spec_sha256 == hashlib.sha256(paths[1][0].read_bytes()).hexdigest())
            except OSError:
                return False
        from engine.pipeline_context import PipelineContext
        requirement_inputs = {}
        explored = []
        for m in self.discovered_modules:
            contract = self.contracts.get(m)
            if not contract:
                continue
            context = PipelineContext.load(m)
            prerequisite_error = "REQUIREMENT_ORACLE_UNAVAILABLE"
            try:
                if context is None:
                    raise ValueError("Owned requirement context unavailable")
                requirement_inputs[m] = context.requirement_records()
                prerequisite_error = "GENERATION_INPUT_UNAVAILABLE"
                generation_inputs[m] = self._generation_scenario(contract, m, requirement_inputs[m])
                input_fingerprints[m] = self._generation_fingerprint(generation_inputs[m])
            except (ValueError, TypeError, OSError):
                contract.status = LifecycleStatus.FAILED
                contract.implement.status = "blocked"
                contract.implement.error_log = prerequisite_error
                contract.implement.failed_at = datetime.now(timezone.utc).isoformat()
                contract.generated_files = None
                contract.generation_binding = None
                contract.ast_validation = None
                contract.test_results = None
                self._executed_results.pop(("core", m), None)
                contract.save()
                continue
            is_auth_blocked = (contract.dom_observation or {}).get("auth_gap", False)
            is_failed = contract.status == LifecycleStatus.FAILED
            # Force regeneration if: auth was blocked, module failed, OR no files exist, OR force flag set
            if self.force_codegen or not accepted(contract, m) or is_auth_blocked or is_failed:
                explored.append(m)
            else:
                log.info("module_spec_cache_hit", module=m)
        if not explored:
            already_generated = [
                m for m in self.discovered_modules
                if accepted(self.contracts.get(m), m)
                and not (self.contracts.get(m) and (self.contracts[m].dom_observation or {}).get("auth_gap", False))
            ]
            if len(already_generated) == len(self.discovered_modules) and len(already_generated) > 0:
                log.info("surgeon_all_modules_cached", count=len(already_generated))
                return True
            log.error("surgeon_no_explored_modules", reason="No modules passed exploration")
            return False
        surgeon = SurgeonAgent(event_stream=None)
        # Build enriched scenarios directly from handoff contracts
        scenarios_to_gen = []
        valid_explored = []
        for m in explored:
            contract = self.contracts[m]
            if contract.explore and contract.explore.status == "blocked":
                if (contract.dom_observation or {}).get("exploration_mode") == "deferred_workflow" or (contract.stable_locators and len(contract.stable_locators) > 0):
                    log.info("unblocking_workflow_module_for_surgeon", module=m)
                    contract.explore.status = "complete"
                else:
                    log.warning("skipping_blocked_module", module=m, reason="Exploration marked blocked (e.g. accessibility gaps)")
                    continue
            if not contract.stable_locators or len(contract.stable_locators) == 0:
                log.warning("providing_fallback_locators", module=m)
                contract.stable_locators = [
                    {"role": "button", "name": "Action", "playwright": "page.getByRole('button')"},
                    {"role": "link", "name": "Navigation", "playwright": "page.getByRole('link')"}
                ]
            valid_explored.append(m)
            scenarios_to_gen.append(generation_inputs[m])
        if not scenarios_to_gen:
            log.warning("surgeon_no_scenarios", reason="No eligible non-blocked modules with stable locators for Surgeon")
            return False
        # Old artifacts may remain for diagnosis, but no old acceptance may survive
        # a new attempt that fails or never records a terminal implementation.
        for m in valid_explored:
            contract = self.contracts[m]
            contract.status = LifecycleStatus.EXPLORED
            contract.implement.status = "pending"
            contract.generated_files = None
            contract.generation_binding = None
            contract.ast_validation = None
            contract.save()
        if self.diff_obligations:
            for sc in scenarios_to_gen:
                sc["workflow_outcomes"] = (sc.get("workflow_outcomes") or []) + self.diff_obligations
        await surgeon.generate_tests(scenarios_to_gen)
        # Reload contracts to inspect updated generated status from disk
        generated_count = 0
        for m in valid_explored:
            reloaded = HandoffContract.load(m)
            if reloaded:
                if accepted(reloaded, m, require_binding=False):
                    reloaded.generation_binding = GenerationBindingModel(
                        input_sha256=input_fingerprints[m],
                        pom_sha256=hashlib.sha256(get_pom_path(m).read_bytes()).hexdigest(),
                        spec_sha256=hashlib.sha256(get_spec_path(m).read_bytes()).hexdigest())
                    reloaded.save()
                    generated_count += 1
                else:
                    reloaded.status = LifecycleStatus.FAILED
                    reloaded.implement.status = "failed"
                    reloaded.implement.error_log = (reloaded.implement.error_log or
                        "Generation did not record accepted artifacts and AST validation")
                    reloaded.generated_files = None
                    reloaded.generation_binding = None
                    reloaded.save()
                self.contracts[m] = reloaded
        log.info("phase_done", phase="SURGEON", generated=generated_count, failed=len(valid_explored) - generated_count)
        return generated_count > 0
    # ── Phase 3b: Multi-Step Journey Graph Synthesis ─────────────────────────
    @workspace_scoped
    async def _phase_journey_graph(self) -> None:
        """
        Synthesizes multi-step user journey state machines connecting discovered modules,
        generates type-safe Playwright journey specs, and validates them via AST gatekeeper.
        """
        log.info("phase_start", phase="JOURNEY_GRAPH")
        try:
            from agents.journey_graph_agent import JourneyGraphAgent
            from agents.journey_surgeon import JourneySurgeon
            agent = JourneyGraphAgent(base_url=self.base_url)
            journeys = agent.synthesize_journeys(list(self.contracts.values()))
            surgeon = JourneySurgeon()
            for j in journeys:
                # Inventory before generation so a failed check stays in the final verdict.
                self.journey_contracts[j.journey_id] = j
                # Inherit API fixtures from participating modules for pre-seeding & teardown
                j_fixtures = []
                for mod in j.participating_modules:
                    c = self.contracts.get(mod)
                    if c and c.api_fixtures:
                        j_fixtures.extend(c.api_fixtures)
                if j_fixtures:
                    j.api_fixtures = j_fixtures
                try:
                    surgeon.generate_journey_spec(j)
                except Exception as exc:
                    j.status = LifecycleStatus.FAILED
                    j.spec_file = None
                    j.test_results = None
                    j.record_failure("codegen", TriageCategory.FAILED_COMPILE,
                                     "Journey generation did not complete: " + type(exc).__name__)
                    log.warning("journey_generation_incomplete", journey_id=j.journey_id,
                                error_type=type(exc).__name__)
            log.info("phase_done", phase="JOURNEY_GRAPH", journeys=len(self.journey_contracts))
        except Exception as e:
            log.warning("journey_graph_phase_error", error=str(e))
    # ── Phase 3c: Adversarial QA & Chaos Testing Engine ──────────────────────
    @workspace_scoped
    async def _phase_adversarial(self) -> None:
        """
        Synthesizes boundary fuzzing, network chaos, and race-condition vectors
        for each discovered module, generates type-safe Playwright specs,
        and validates them via AST gatekeeper before atomic promotion.
        """
        log.info("phase_start", phase="ADVERSARIAL")
        try:
            from agents.adversarial_agent import AdversarialAgent
            from agents.adversarial_surgeon import AdversarialSurgeon
            agent = AdversarialAgent()
            surgeon = AdversarialSurgeon()
            for module in self.discovered_modules:
                contract = self.contracts.get(module)
                if not contract:
                    continue
                slug = contract.module_slug or (contract.module.strip("/").replace(".", "_") or "home")
                adv_contract = agent.synthesize_scenarios(contract)
                if adv_contract:
                    self.adversarial_contracts[slug] = adv_contract
                    try:
                        surgeon.generate_adversarial_spec(adv_contract)
                    except Exception as exc:
                        adv_contract.status = LifecycleStatus.FAILED
                        adv_contract.spec_file = None
                        adv_contract.test_results = None
                        adv_contract.record_failure("codegen", TriageCategory.FAILED_COMPILE,
                                                    "Adversarial generation did not complete: " + type(exc).__name__)
                        log.warning("adversarial_generation_incomplete", module=slug,
                                    error_type=type(exc).__name__)
            log.info("phase_done", phase="ADVERSARIAL", contracts=len(self.adversarial_contracts))
        except Exception as e:
            log.warning("adversarial_phase_error", error=str(e))
    # ── Phase 3d: Dual-Channel Visual Perception & Set-of-Marks ──────────────
    @workspace_scoped
    async def _phase_visual_perception(self) -> None:
        """
        Executes Dual-Channel Visual Perception across discovered modules:
        Detects visual/semantic gaps (canvas, SVG, unlabelled interactive elements),
        generates Set-of-Marks (SoM) annotated screenshots, and synthesizes type-safe
        .visual.spec.ts suites validated through the AST Gatekeeper.
        """
        log.info("phase_start", phase="VISUAL_PERCEPTION")
        try:
            from agents.som_vision import SoMVisionAgent
            from agents.visual_surgeon import VisualSurgeon
            agent = SoMVisionAgent()
            surgeon = VisualSurgeon()
            for module in self.discovered_modules:
                contract = self.contracts.get(module)
                if not contract:
                    continue
                slug = contract.module_slug or (contract.module.strip("/").replace(".", "_") or "home")
                stable = contract.stable_locators or []
                vis_contract = await agent.analyze_module(
                    module=contract.module,
                    base_url=self.base_url,
                    stable_locators=stable,
                )
                if vis_contract:
                    self.visual_contracts[slug] = vis_contract
                    try:
                        surgeon.generate_visual_spec(vis_contract)
                        contract.visual_targets = [t.model_dump() for t in vis_contract.visual_targets]
                        contract.save()
                    except Exception as exc:
                        vis_contract.status = LifecycleStatus.FAILED
                        vis_contract.spec_file = None
                        vis_contract.test_results = None
                        vis_contract.record_failure("codegen", TriageCategory.FAILED_COMPILE,
                                                    "Visual generation did not complete: " + type(exc).__name__)
                        log.warning("visual_generation_incomplete", module=slug,
                                    error_type=type(exc).__name__)
            log.info("phase_done", phase="VISUAL_PERCEPTION", contracts=len(self.visual_contracts))
        except Exception as e:
            log.warning("visual_perception_phase_error", error=str(e))
    # ── Phase 4: Runtime Audit & Deterministic Healing ───────────────────────
    @workspace_scoped
    async def _phase_auditor(self) -> None:
        """Execute registered specs and attribute real assertion evidence to each check."""
        from engine.playwright_runner import execute_suite
        grouped = {
            "core": self.contracts, "journey": self.journey_contracts,
            "adversarial": self.adversarial_contracts, "visual": self.visual_contracts,
        }
        for suite, contracts in grouped.items():
            if suite not in self.required_suites:
                continue
            specs = {}
            for check_id, contract in contracts.items():
                if contract.status not in (LifecycleStatus.GENERATED, LifecycleStatus.PASSED, LifecycleStatus.HEALED):
                    contract.test_results = TestExecutionResultsModel(
                        run_id=self.run_id, unverified_count=1,
                        runner_error="Generation did not reach an accepted executable state")
                    continue
                if suite == "core":
                    if (contract.dom_observation or {}).get("auth_gap"):
                        contract.test_results = TestExecutionResultsModel(
                            run_id=self.run_id, unverified_count=1)
                        continue
                    path = contract.generated_files.spec_file if contract.generated_files else None
                else:
                    path = contract.spec_file
                if not path:
                    contract.test_results = TestExecutionResultsModel(
                        run_id=self.run_id, runner_error="Required generated spec is absent")
                    continue
                specs[check_id] = Path(path)
            from engine.cleanup_evidence import build_cleanup_plan
            cleanup_fixtures = {key: list(getattr(contracts[key], "api_fixtures", [])) for key in specs}
            plan = build_cleanup_plan(self.run_id, suite, specs, cleanup_fixtures)
            self._cleanup_plans[suite] = (plan, None)
            for check in plan.checks:
                if check.check_id not in self.required_cleanup_checks:
                    self.required_cleanup_checks.append(check.check_id)
            from validators.action_ablation import run_lifecycle_hook
            eff_ss = self._effective_storage_state_path()
            _baseline_run_id = f"{self.run_id_prefix}-baseline"
            _prev_run_id_env = os.environ.get("ABLATION_RUN_ID")
            _prev_ss_env = os.environ.get("PLAYWRIGHT_STORAGE_STATE")
            os.environ["ABLATION_RUN_ID"] = _baseline_run_id
            if eff_ss is not None:
                os.environ["PLAYWRIGHT_STORAGE_STATE"] = str(eff_ss)
            _baseline_t0 = time.monotonic()
            try:
                if self.reset_state_cmd:
                    _rst_proc = run_lifecycle_hook(self.reset_state_cmd, env=os.environ.copy(), cwd=Path.cwd())
                    if _rst_proc.returncode != 0:
                        raise RuntimeError(f"reset_state_cmd failed before baseline ({_rst_proc.returncode}): {_rst_proc.stderr}")
                if self.setup_cmd:
                    _setup_proc = run_lifecycle_hook(self.setup_cmd, env=os.environ.copy(), cwd=Path.cwd())
                    if _setup_proc.returncode != 0:
                        raise RuntimeError(f"setup_cmd failed before baseline ({_setup_proc.returncode}): {_setup_proc.stderr}")
                results = await execute_suite(
                    specs,
                    suite,
                    self.run_id,
                    self.run_artifacts,
                    self.base_url,
                    self.use_auth,
                    self.headless,
                    cleanup_fixtures=cleanup_fixtures,
                    storage_state_path=eff_ss,
                    extra_http_headers=getattr(self, "extra_http_headers", None),
                )
            finally:
                _baseline_elapsed_ms = max(100.0, (time.monotonic() - _baseline_t0) * 1000.0)
                _baseline_step_ms = _baseline_elapsed_ms / max(1, len(specs) * 3)
                if self.teardown_cmd:
                    try:
                        run_lifecycle_hook(self.teardown_cmd, env=os.environ.copy(), cwd=Path.cwd())
                    except Exception as _td_err:
                        log.warning("baseline_teardown_failed", error=str(_td_err))
                if _prev_run_id_env is None:
                    os.environ.pop("ABLATION_RUN_ID", None)
                else:
                    os.environ["ABLATION_RUN_ID"] = _prev_run_id_env
                if _prev_ss_env is None:
                    os.environ.pop("PLAYWRIGHT_STORAGE_STATE", None)
                else:
                    os.environ["PLAYWRIGHT_STORAGE_STATE"] = _prev_ss_env
            report = next((r.cleanup_evidence_path for r in results.values() if r.cleanup_evidence_path), None)
            self._cleanup_plans[suite] = (plan, Path(report) if report else self.run_artifacts / "__missing_cleanup_report__")
            for check_id, result in results.items():
                contract = contracts[check_id]
                contract.test_results = result
                self._executed_results[(suite, check_id)] = result.model_copy(deep=True)
                contract.status = LifecycleStatus.PASSED if result.passed else LifecycleStatus.FAILED
                if suite == "core":
                    contract.execute.status = "complete" if result.passed else "failed"
                contract.save()
                if not result.passed:
                    try:
                        self._check_compiler_trace_divergence(suite, check_id, contract, result)
                    except Exception as diag_err:
                        log.debug("compiler_divergence_check_skipped", error=str(diag_err))
                elif self.verify_ablation and suite == "core":
                    if not hasattr(self, "_ablation_verdicts"):
                        self._ablation_verdicts = {}
                    if not hasattr(self, "_ablation_reports"):
                        self._ablation_reports = {}
                    try:
                        from validators.action_ablation import run_action_ablation
                        from validators.run_budget import evaluate_mutation_score_threshold
                        from validators.report_exporters import write_ci_reports

                        spec_f = getattr(getattr(contract, "generated_files", None), "spec_file", None)
                        pom_f = getattr(getattr(contract, "generated_files", None), "pom_file", None)
                        if spec_f and Path(spec_f).exists():
                            _spec_p = Path(spec_f)
                            _pom_p = Path(pom_f) if pom_f and Path(pom_f).exists() else None
                            _cand_ir = _spec_p.parent.parent / "ir" / f"{_spec_p.name.removesuffix('.spec.ts')}.test_plan_ir.json"
                            _ab_env_extra = {
                                "BASE_URL": self.base_url,
                                "PLAYWRIGHT_BASE_URL": self.base_url,
                                "QA_WORKSPACE_OUTPUT": str(self.workspace.output),
                                **({"QA_RESET_STATE_CMD": self.reset_state_cmd} if self.reset_state_cmd else {}),
                                **({"NO_AUTH": "1", "USE_AUTH": "0"} if not self.use_auth else {}),
                            }
                            ab_res = run_action_ablation(
                                _spec_p,
                                _pom_p,
                                normal_passed=True,
                                env_extra=_ab_env_extra,
                                ir_path=_cand_ir if _cand_ir.exists() else None,
                                storage_state_path=eff_ss,
                                run_id_prefix=self.run_id_prefix,
                                setup_cmd=self.setup_cmd,
                                teardown_cmd=self.teardown_cmd,
                                ablation_mode=self.ablation_mode,
                                max_mutations=self.max_mutations,
                                ablation_workers=self.ablation_workers,
                                serialize_hooks=self.serialize_hooks,
                                budget_tracker=self.budget_tracker,
                                baseline_step_ms=_baseline_step_ms,
                                baseline_total_ms=_baseline_elapsed_ms,
                                extra_http_headers=getattr(self, "extra_http_headers", None),
                            )
                            if self.pr_diff_filter_result is not None:
                                ab_res["pr_diff_filter"] = self.pr_diff_filter_result
                            _thresh = evaluate_mutation_score_threshold(ab_res.get("mutation_score"), self.min_mutation_score)
                            ab_res["mutation_score_threshold"] = _thresh
                            if _thresh["enforced"] and not _thresh["passed"]:
                                ab_res["verdict"] = "SURVIVED"

                            pre_hardening_score = ab_res.get("mutation_score")
                            ab_res["pre_hardening_score"] = pre_hardening_score
                            ab_res["post_hardening_score"] = ab_res.get("mutation_score")
                            ab_res.setdefault("hardening_attempts", 0)
                            ab_res.setdefault("baseline_verified_consecutive_passes", 1)

                            needs_hardening = (
                                ab_res.get("verdict") == "SURVIVED"
                                or int(ab_res.get("survived_count") or 0) > 0
                            ) and ab_res.get("verdict") != "APP_REGRESSION"
                            if needs_hardening:
                                ab_res, result = await self._run_closed_loop_ablation_hardening(
                                    suite=suite,
                                    check_id=check_id,
                                    contract=contract,
                                    result=result,
                                    spec_p=_spec_p,
                                    pom_p=_pom_p,
                                    ir_path=_cand_ir,
                                    ab_res=ab_res,
                                    pre_hardening_score=pre_hardening_score,
                                    baseline_step_ms=_baseline_step_ms,
                                    baseline_elapsed_ms=_baseline_elapsed_ms,
                                    cleanup_fixtures=cleanup_fixtures,
                                    eff_ss=eff_ss,
                                    plan=plan,
                                )

                            if int(ab_res.get("survived_count") or 0) > 0 and int(ab_res.get("infra_error_count") or 0) == 0 and ab_res.get("verdict") != "APP_REGRESSION":
                                ab_res, result = await self._run_one_shot_ablation_tightener(
                                    suite=suite,
                                    check_id=check_id,
                                    contract=contract,
                                    result=result,
                                    spec_p=_spec_p,
                                    pom_p=_pom_p,
                                    ir_path=_cand_ir if _cand_ir and _cand_ir.exists() else None,
                                    ab_res=ab_res,
                                    aria_snapshot="",
                                )
                                if getattr(self, "_repair_telemetry", None):
                                    _rt_p = self.workspace.output / "repair_telemetry.json"
                                    _rt_p.parent.mkdir(parents=True, exist_ok=True)
                                    _rt_p.write_text(json.dumps(self._repair_telemetry, indent=2), encoding="utf-8")

                            self._run_and_attach_runtime_bug_audit(check_id, ab_res, result)
                            try:
                                write_ci_reports(
                                    ab_res,
                                    report_md=self.report_md,
                                    report_junit=self.report_junit,
                                    report_sarif=self.report_sarif,
                                )
                            except Exception as _rep_err:
                                log.warning("ci_report_export_failed", error=str(_rep_err))
                            self._ablation_verdicts[(suite, check_id)] = ab_res["verdict"]
                            self._ablation_reports[(suite, check_id)] = ab_res
                            try:
                                ab_dir = Path(result.evidence_paths[0]).parent if getattr(result, "evidence_paths", None) else (self.run_artifacts / suite)
                                ab_dir.mkdir(parents=True, exist_ok=True)
                                ab_report_path = ab_dir / "ablation_report.json"
                                ab_report_path.write_text(json.dumps(ab_res, indent=2, default=str), encoding="utf-8")
                                ab_path_str = str(ab_report_path.resolve())
                                if not hasattr(self, "_ablation_report_paths"):
                                    self._ablation_report_paths = {}
                                self._ablation_report_paths[(suite, check_id)] = ab_path_str
                                if hasattr(result, "evidence_paths") and isinstance(result.evidence_paths, list):
                                    if ab_path_str not in result.evidence_paths:
                                        result.evidence_paths.append(ab_path_str)
                                if getattr(contract, "test_results", None) is not None and isinstance(contract.test_results.evidence_paths, list):
                                    if ab_path_str not in contract.test_results.evidence_paths:
                                        contract.test_results.evidence_paths.append(ab_path_str)
                                self._executed_results[(suite, check_id)] = result.model_copy(deep=True)
                                contract.save()
                            except Exception as ab_io_err:
                                log.warning("ablation_report_write_error", check_id=check_id, error=str(ab_io_err))
                            log.info(
                                "action_ablation_result",
                                check_id=check_id,
                                verdict=ab_res["verdict"],
                                ablated_count=len(ab_res.get("ablated_lines") or []),
                                ablation_mode=ab_res.get("ablation_mode"),
                                ablation_engine=ab_res.get("ablation_engine"),
                                pre_hardening_score=ab_res.get("pre_hardening_score"),
                                post_hardening_score=ab_res.get("post_hardening_score"),
                                hardening_attempts=ab_res.get("hardening_attempts"),
                            )
                    except Exception as ab_err:
                        self._ablation_verdicts[(suite, check_id)] = "ERROR"
                        log.warning("action_ablation_error", check_id=check_id, error=str(ab_err))
        log.info("phase_done", phase="AUDITOR", evidence_root=str(self.run_artifacts))

    async def _run_closed_loop_ablation_hardening(
        self,
        *,
        suite: str,
        check_id: str,
        contract: Any,
        result: Any,
        spec_p: Path,
        pom_p: Optional[Path],
        ir_path: Path,
        ab_res: dict,
        pre_hardening_score: Any,
        baseline_step_ms: float,
        baseline_elapsed_ms: float,
        cleanup_fixtures: dict,
        eff_ss: Optional[Path],
        plan: Any,
    ) -> tuple[dict, Any]:
        """Run bounded (max 2 attempts) closed-loop hardening with AST gate + 2x consecutive baseline verification."""
        if str(ab_res.get("verdict") or "").upper() == "INFRA_ERROR":
            log.info("ablation_hardening_skipped_infra_error", module=check_id, error_type=ab_res.get("error_type"))
            return ab_res, result
        _active_compiler = (getattr(self, "compiler", None) or os.getenv("QA_COMPILER_VERSION") or "v2").strip().lower()
        if _active_compiler == "v3":
            log.info(
                "v3_hardening_legacy_ir_compiler_blocked",
                module=check_id,
                verdict=ab_res.get("verdict"),
                reason="Hard invariant: --compiler v3 never falls back to legacy utils/ir_compiler.py",
            )
            return ab_res, result
        from agents.surgeon_unified import run_ast_validator_async
        from engine.pipeline_context import PipelineContext
        from engine.playwright_runner import execute_suite
        from utils.ablation_hardener import classify_ablation_survivor
        from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files
        from utils.naming import get_pom_class_name, get_pom_path
        from utils.trace_synthesis import CompactionOverflowError, compact_workflow_trace
        from validators.action_ablation import run_action_ablation, run_lifecycle_hook
        from validators.report_exporters import write_ci_reports
        from validators.run_budget import evaluate_mutation_score_threshold

        observations = (contract.dom_observation or {}).get("workflow_observations", {})
        if not observations:
            return ab_res, result

        try:
            compact_trace = compact_workflow_trace(observations)
        except CompactionOverflowError as ov_err:
            log.warning(
                "compaction_overflow_detected",
                module=check_id,
                recommended_scope=ov_err.recommended_scope,
                current_chars=ov_err.current_chars,
                max_characters=ov_err.max_characters,
                protected_breakdown=ov_err.protected_breakdown,
            )
            if not hasattr(self, "_compaction_overflow_records"):
                self._compaction_overflow_records = {}
            self._compaction_overflow_records[check_id] = {
                "failure_class": "COMPACTION_OVERFLOW",
                "recommended_scope": ov_err.recommended_scope,
                "current_chars": ov_err.current_chars,
                "max_characters": ov_err.max_characters,
                "protected_breakdown": ov_err.protected_breakdown,
                "step_index": ov_err.step_index,
            }
            ab_res["verdict"] = "ERROR"
            return ab_res, result
        except Exception as comp_err:
            log.warning("hardening_trace_compaction_failed", module=check_id, error=str(comp_err))
            return ab_res, result

        target_pom_p = pom_p if pom_p is not None else get_pom_path(check_id)
        _snaps = observations.get("snapshots") or []
        _acts = observations.get("actions") or []
        _init_snap = (
            observations.get("initial_snapshot")
            or (_snaps[0] if isinstance(_snaps, list) and _snaps else "")
            or (_acts[0].get("before_snapshot") if isinstance(_acts, list) and _acts and isinstance(_acts[0], dict) else "")
        )
        _final_snap = (
            (_snaps[-1] if isinstance(_snaps, list) and _snaps else "")
            or (_acts[-1].get("after_snapshot") if isinstance(_acts, list) and _acts and isinstance(_acts[-1], dict) else "")
        )

        req_id = "FR-1"
        req_desc = f"Workflow execution for {check_id}"
        p_ctx = PipelineContext.load(check_id)
        workflow_outcomes = (observations.get("outcome_tracker") or {}).get("outcomes") or []
        if p_ctx is not None:
            try:
                recs = p_ctx.requirement_records()
                if recs and isinstance(recs[0], dict):
                    r0 = recs[0]
                    req_id = r0.get("req_id") or r0.get("id") or "FR-1"
                    req_desc = r0.get("description") or r0.get("feature_name") or req_desc
                if not workflow_outcomes:
                    workflow_outcomes = [
                        {
                            "outcome_id": r.get("req_id") or f"O{i + 1}",
                            "requested": r.get("description") or r.get("feature_name") or "",
                        }
                        for i, r in enumerate(recs)
                        if isinstance(r, dict)
                    ]
            except Exception:
                pass
        test_title = f"{req_id}: {req_desc[:100]}"
        class_name = get_pom_class_name(check_id)
        _ab_env_extra = {
                                "BASE_URL": self.base_url,
                                "PLAYWRIGHT_BASE_URL": self.base_url,
                                "QA_WORKSPACE_OUTPUT": str(self.workspace.output),
                                **({"QA_RESET_STATE_CMD": self.reset_state_cmd} if self.reset_state_cmd else {}),
                                **({"NO_AUTH": "1", "USE_AUTH": "0"} if not self.use_auth else {}),
                            }

        for attempt in (1, 2):
            hardening_ctx = classify_ablation_survivor(
                ab_res,
                initial_snapshot=str(_init_snap or ""),
                final_snapshot=str(_final_snap or ""),
                attempt=attempt,
                max_attempts=2,
                normal_observation={
                    "url": observations.get("final_url") or "",
                    "aria_snapshot": str(_final_snap or ""),
                    "input_states": observations.get("live_input_values") or {},
                },
                compact_trace=compact_trace,
                survived_mutations=ab_res.get("survived_mutations"),
            )
            if not hardening_ctx.can_harden:
                break

            pom_backup = target_pom_p.read_bytes() if target_pom_p.exists() else None
            spec_backup = spec_p.read_bytes() if spec_p.exists() else None
            ir_backup = ir_path.read_bytes() if ir_path.exists() else None

            def _restore_backups() -> None:
                if pom_backup is not None:
                    target_pom_p.write_bytes(pom_backup)
                if spec_backup is not None:
                    spec_p.write_bytes(spec_backup)
                if ir_backup is not None:
                    ir_path.write_bytes(ir_backup)
                elif ir_path.exists():
                    ir_path.unlink(missing_ok=True)

            try:
                ir = compile_trace_to_test_plan_ir(
                    module_name=check_id,
                    class_name=class_name,
                    test_title=test_title,
                    compact_trace=compact_trace,
                    workflow_outcomes=workflow_outcomes,
                    base_url=self.base_url,
                    ablation_feedback=hardening_ctx,
                    storage_state_path=str(eff_ss) if eff_ss is not None else None,
                    extra_http_headers=getattr(self, "extra_http_headers", None) or {},
                )
                emit_test_plan_to_files(ir, str(target_pom_p), str(spec_p))
                try:
                    from utils.failure_observation_codegen import bind_failure_observation
                    raw_spec_txt = spec_p.read_text(encoding="utf-8")
                    if "./_qa/failure_observation" not in raw_spec_txt:
                        bound_spec_txt = bind_failure_observation(raw_spec_txt, spec_p.parent)
                        spec_p.write_text(bound_spec_txt, encoding="utf-8")
                except Exception as _bind_err:
                    log.debug("hardening_failure_observation_bind_skipped", module=check_id, error=str(_bind_err))
                ir_path.parent.mkdir(parents=True, exist_ok=True)
                ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
            except Exception as compile_err:
                _restore_backups()
                log.error("hardening_recompile_failed", module=check_id, attempt=attempt, error=str(compile_err))
                ab_res["verdict"] = "ERROR"
                ab_res["hardening_attempts"] = attempt
                ab_res["baseline_verified_consecutive_passes"] = 0
                break

            ast_extra_env = {}
            if compact_trace.get("non_visible_targets"):
                ast_extra_env["QA_NON_VISIBLE_TARGETS"] = json.dumps(compact_trace["non_visible_targets"])
            if compact_trace.get("duplicate_roles"):
                ast_extra_env["QA_DUPLICATE_ROLES"] = json.dumps(compact_trace["duplicate_roles"])
            ast_code, ast_output = await run_ast_validator_async(target_pom_p, spec_p, extra_env=ast_extra_env or None)
            if ast_code != 0:
                _restore_backups()
                log.error("hardening_ast_validation_failed", module=check_id, attempt=attempt, error=ast_output[:500])
                ab_res["verdict"] = "ERROR"
                ab_res["hardening_attempts"] = attempt
                ab_res["baseline_verified_consecutive_passes"] = 0
                break

            consecutive_passes = 0
            pass_2_res = None
            pass_failed = False
            single_cleanup = {check_id: list(cleanup_fixtures.get(check_id, []))}
            for pass_num in (1, 2):
                _prev_run_id_env = os.environ.get("ABLATION_RUN_ID")
                _prev_ss_env = os.environ.get("PLAYWRIGHT_STORAGE_STATE")
                os.environ["ABLATION_RUN_ID"] = f"{self.run_id_prefix}-hardened-a{attempt}-b{pass_num}"
                if eff_ss is not None:
                    os.environ["PLAYWRIGHT_STORAGE_STATE"] = str(eff_ss)
                pass_res_map = {}
                setup_failed = False
                try:
                    if self.reset_state_cmd:
                        _rst_proc = run_lifecycle_hook(self.reset_state_cmd, env=os.environ.copy(), cwd=Path.cwd())
                        if _rst_proc.returncode != 0:
                            raise RuntimeError(f"reset_state_cmd failed before baseline ({_rst_proc.returncode}): {_rst_proc.stderr}")
                    if self.setup_cmd:
                        _setup_proc = run_lifecycle_hook(self.setup_cmd, env=os.environ.copy(), cwd=Path.cwd())
                        if _setup_proc.returncode != 0:
                            setup_failed = True
                            log.warning("hardening_setup_cmd_failed", module=check_id, attempt=attempt, pass_num=pass_num, code=_setup_proc.returncode)
                    if not setup_failed:
                        pass_res_map = await execute_suite(
                            {check_id: spec_p},
                            suite,
                            self.run_id,
                            self.run_artifacts,
                            self.base_url,
                            self.use_auth,
                            self.headless,
                            cleanup_fixtures=single_cleanup,
                            storage_state_path=eff_ss,
                            extra_http_headers=getattr(self, "extra_http_headers", None),
                        )
                finally:
                    if self.teardown_cmd:
                        try:
                            run_lifecycle_hook(self.teardown_cmd, env=os.environ.copy(), cwd=Path.cwd())
                        except Exception as _td_err:
                            log.warning("hardening_teardown_failed", module=check_id, error=str(_td_err))
                    if _prev_run_id_env is None:
                        os.environ.pop("ABLATION_RUN_ID", None)
                    else:
                        os.environ["ABLATION_RUN_ID"] = _prev_run_id_env
                    if _prev_ss_env is None:
                        os.environ.pop("PLAYWRIGHT_STORAGE_STATE", None)
                    else:
                        os.environ["PLAYWRIGHT_STORAGE_STATE"] = _prev_ss_env

                p_res = pass_res_map.get(check_id) if not setup_failed else None
                pass_ok = bool(
                    p_res is not None
                    and p_res.passed
                    and p_res.fail_count == 0
                    and not p_res.runner_error
                    and p_res.assertions_executed > 0
                )
                if not pass_ok:
                    pass_failed = True
                    break
                consecutive_passes += 1
                if pass_num == 2:
                    pass_2_res = p_res

            if pass_failed or consecutive_passes < 2 or pass_2_res is None:
                _restore_backups()
                log.warning(
                    "hardening_baseline_verification_failed",
                    module=check_id,
                    attempt=attempt,
                    consecutive_passes=consecutive_passes,
                )
                ab_res["hardening_attempts"] = attempt
                ab_res["baseline_verified_consecutive_passes"] = consecutive_passes
                break

            # Sync contract and execution evidence from the 2nd consecutive clean pass
            contract.ast_validation = AstValidationModel(
                exit_code=0,
                passed=True,
                attempts=attempt,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
            if contract.generation_binding is not None:
                contract.generation_binding.pom_sha256 = hashlib.sha256(target_pom_p.read_bytes()).hexdigest()
                contract.generation_binding.spec_sha256 = hashlib.sha256(spec_p.read_bytes()).hexdigest()
            contract.test_results = pass_2_res
            contract.status = LifecycleStatus.PASSED
            contract.execute.status = "complete"
            result = pass_2_res
            self._executed_results[(suite, check_id)] = pass_2_res.model_copy(deep=True)
            if getattr(pass_2_res, "cleanup_evidence_path", None):
                self._cleanup_plans[suite] = (plan, Path(pass_2_res.cleanup_evidence_path))
            contract.save()

            new_ab_res = run_action_ablation(
                spec_p,
                target_pom_p if target_pom_p.exists() else None,
                normal_passed=True,
                env_extra=_ab_env_extra,
                ir_path=ir_path if ir_path.exists() else None,
                storage_state_path=eff_ss,
                run_id_prefix=f"{self.run_id_prefix}-h{attempt}",
                setup_cmd=self.setup_cmd,
                teardown_cmd=self.teardown_cmd,
                ablation_mode=self.ablation_mode,
                max_mutations=self.max_mutations,
                ablation_workers=self.ablation_workers,
                serialize_hooks=self.serialize_hooks,
                budget_tracker=self.budget_tracker,
                baseline_step_ms=baseline_step_ms,
                baseline_total_ms=baseline_elapsed_ms,
                extra_http_headers=getattr(self, "extra_http_headers", None),
            )
            if self.pr_diff_filter_result is not None:
                new_ab_res["pr_diff_filter"] = self.pr_diff_filter_result
            _thresh = evaluate_mutation_score_threshold(new_ab_res.get("mutation_score"), self.min_mutation_score)
            new_ab_res["mutation_score_threshold"] = _thresh
            if _thresh["enforced"] and not _thresh["passed"]:
                new_ab_res["verdict"] = "SURVIVED"
            new_ab_res["pre_hardening_score"] = pre_hardening_score
            new_ab_res["post_hardening_score"] = new_ab_res.get("mutation_score")
            new_ab_res["hardening_attempts"] = attempt
            new_ab_res["baseline_verified_consecutive_passes"] = 2
            ab_res = new_ab_res

            try:
                write_ci_reports(
                    ab_res,
                    report_md=self.report_md,
                    report_junit=self.report_junit,
                    report_sarif=self.report_sarif,
                )
            except Exception as _rep_err:
                log.warning("ci_report_export_failed", error=str(_rep_err))

            if ab_res.get("verdict") == "KILLED" and int(ab_res.get("survived_count") or 0) == 0:
                break

        return ab_res, result

    async def _run_one_shot_ablation_tightener(
        self,
        *,
        suite: str,
        check_id: str,
        contract: Any,
        result: Any,
        spec_p: Path,
        pom_p: Optional[Path],
        ir_path: Optional[Path],
        ab_res: dict,
        aria_snapshot: str = "",
    ) -> tuple[dict, Any]:
        """1-shot bounded ablation-guided assertion tightening when SURVIVED > 0 and INFRA_ERROR == 0."""
        import difflib as _difflib
        from agents.healer_v2 import ActiveHealer, is_non_locator_matcher_error, load_failure_dom_snapshot
        from engine.playwright_runner import execute_suite
        from utils.repair_integrity import validate_active_healer_patch
        from validators.action_ablation import run_action_ablation
        from validators.run_budget import evaluate_mutation_score_threshold

        survived_before = int(ab_res.get("survived_count") or 0)
        infra_before = int(ab_res.get("infra_error_count") or 0)
        if not hasattr(self, "_repair_telemetry"):
            self._repair_telemetry = {}
        tel = self._repair_telemetry.setdefault(
            check_id,
            {
                "zero_token_applied": False,
                "active_healer_attempts": 0,
                "active_healer_status": "not_needed",
                "final_reason": "",
            },
        )
        tighten_meta = {
            "ablation_tighten_attempted": False,
            "ablation_tighten_status": "skipped",
            "survived_before": survived_before,
            "survived_after": survived_before,
        }
        if survived_before <= 0 or infra_before > 0 or ab_res.get("verdict") == "APP_REGRESSION" or not spec_p.exists() or not pom_p or not pom_p.exists():
            tel.update(tighten_meta)
            ab_res["ablation_tightener"] = dict(tighten_meta)
            return ab_res, result

        # Load observed ARIA snapshot from execution evidence if not already provided
        eff_aria = aria_snapshot
        if not eff_aria and result and getattr(result, "evidence_paths", None):
            try:
                ev_p = Path(result.evidence_paths[0])
                if ev_p.exists():
                    ev_doc = json.loads(ev_p.read_text(encoding="utf-8", errors="replace"))
                    for _t in ev_doc.get("tests", []):
                        for _obs in _t.get("observations", []):
                            if _obs.get("snapshot"):
                                eff_aria = str(_obs["snapshot"])
                                break
                        if eff_aria:
                            break
            except Exception:
                pass

        orig_spec_bytes = spec_p.read_bytes()
        orig_pom_bytes = pom_p.read_bytes()
        orig_spec = orig_spec_bytes.decode("utf-8")
        orig_pom = orig_pom_bytes.decode("utf-8")
        survived_list = list(ab_res.get("survived_mutations") or [])
        if not survived_list:
            survived_list = [
                m for m in (ab_res.get("mutations") or [])
                if str(m.get("classification") or m.get("status") or "").upper() == "SURVIVED"
            ]

        tighten_meta["ablation_tighten_attempted"] = True
        healer = ActiveHealer()
        proposal = await healer.propose_ablation_tightening(
            module=check_id,
            survived_mutations=survived_list,
            aria_snapshot=eff_aria,
            pom_code=orig_pom,
            spec_code=orig_spec,
        )
        if not proposal or not proposal.get("fixed_spec"):
            tighten_meta["ablation_tighten_status"] = "rolled_back"
            tel.update(tighten_meta)
            ab_res["ablation_tightener"] = dict(tighten_meta)
            return ab_res, result

        cand_spec = proposal["fixed_spec"]
        cand_pom = proposal.get("fixed_pom") or orig_pom
        ok_guard, guard_reason = validate_active_healer_patch(
            before_pom=orig_pom,
            after_pom=cand_pom,
            before_spec=orig_spec,
            after_spec=cand_spec,
            pom_path=pom_p,
            spec_path=spec_p,
            strictly_additive_assertions=True,
        )
        if not ok_guard:
            tighten_meta["ablation_tighten_status"] = "rejected_guard"
            tighten_meta["guard_reason"] = guard_reason
            tel.update(tighten_meta)
            ab_res["ablation_tightener"] = dict(tighten_meta)
            log.warning("ablation_tighten_rejected_guard", check_id=check_id, reason=guard_reason)
            return ab_res, result

        # Apply candidate, verify Playwright replay, then re-run ablation
        spec_p.write_text(cand_spec, encoding="utf-8")
        if cand_pom != orig_pom:
            pom_p.write_text(cand_pom, encoding="utf-8")
        try:
            retest_map = await execute_suite(
                {check_id: spec_p},
                suite,
                self.run_id,
                self.workspace.root,
                self.base_url,
                self.use_auth,
                self.headless,
                timeout=120,
                storage_state_path=getattr(self, "storage_state_path", None),
                extra_http_headers=getattr(self, "extra_http_headers", None),
            )
            retest_res = retest_map.get(check_id)
        except Exception as exc:
            retest_res = None
            log.warning("ablation_tighten_retest_error", check_id=check_id, error=str(exc))

        if not (retest_res and retest_res.passed and not retest_res.runner_error):
            spec_p.write_bytes(orig_spec_bytes)
            pom_p.write_bytes(orig_pom_bytes)
            tighten_meta["ablation_tighten_status"] = "rolled_back"
            tel.update(tighten_meta)
            ab_res["ablation_tightener"] = dict(tighten_meta)
            return ab_res, result

        new_ab = run_action_ablation(
            spec_p,
            pom_p,
            normal_passed=True,
            env_extra={
                "BASE_URL": self.base_url,
                "PLAYWRIGHT_BASE_URL": self.base_url,
                "QA_WORKSPACE_OUTPUT": str(self.workspace.output),
                **({"NO_AUTH": "1", "USE_AUTH": "0"} if not self.use_auth else {}),
            },
            ir_path=ir_path if (ir_path and ir_path.exists()) else None,
            storage_state_path=getattr(self, "storage_state_path", None),
            run_id_prefix=self.run_id_prefix,
            setup_cmd=self.setup_cmd,
            teardown_cmd=self.teardown_cmd,
            ablation_mode=self.ablation_mode,
            max_mutations=self.max_mutations,
            ablation_workers=self.ablation_workers,
            serialize_hooks=self.serialize_hooks,
            budget_tracker=self.budget_tracker,
            extra_http_headers=getattr(self, "extra_http_headers", None),
        )
        _thresh = evaluate_mutation_score_threshold(new_ab.get("mutation_score"), self.min_mutation_score)
        new_ab["mutation_score_threshold"] = _thresh
        if _thresh["enforced"] and not _thresh["passed"]:
            new_ab["verdict"] = "SURVIVED"

        survived_after = int(new_ab.get("survived_count") or 0)
        infra_after = int(new_ab.get("infra_error_count") or 0)
        if survived_after < survived_before and infra_after == 0:
            tighten_meta["ablation_tighten_status"] = "improved"
            tighten_meta["survived_after"] = survived_after
            tighten_meta["tighten_spec_diff"] = "".join(
                _difflib.unified_diff(
                    orig_spec.splitlines(keepends=True),
                    cand_spec.splitlines(keepends=True),
                    fromfile=f"a/{spec_p.name}",
                    tofile=f"b/{spec_p.name}",
                )
            )
            if cand_pom != orig_pom:
                tighten_meta["tighten_pom_diff"] = "".join(
                    _difflib.unified_diff(
                        orig_pom.splitlines(keepends=True),
                        cand_pom.splitlines(keepends=True),
                        fromfile=f"a/{pom_p.name}",
                        tofile=f"b/{pom_p.name}",
                    )
                )
            new_ab["pre_hardening_mutation_score"] = ab_res.get("pre_hardening_mutation_score", ab_res.get("mutation_score"))
            new_ab["ablation_tightener"] = dict(tighten_meta)
            tel.update(tighten_meta)
            if contract is not None:
                self._refresh_contract_source_hashes(contract, pom_p, spec_p)
                contract.test_results = retest_res
                contract.save()
            self._executed_results[(suite, check_id)] = retest_res
            log.info("ablation_tighten_improved", check_id=check_id, survived_before=survived_before, survived_after=survived_after)
            return new_ab, retest_res

        # Did not strictly reduce SURVIVED (or introduced infra error) -> roll back cleanly (byte-exact)
        spec_p.write_bytes(orig_spec_bytes)
        pom_p.write_bytes(orig_pom_bytes)
        tighten_meta["ablation_tighten_status"] = "rolled_back"
        tighten_meta["survived_after"] = survived_before
        tel.update(tighten_meta)
        ab_res["ablation_tightener"] = dict(tighten_meta)
        log.info("ablation_tighten_rolled_back", check_id=check_id, survived_before=survived_before, candidate_survived=survived_after)
        return ab_res, result

    @staticmethod
    def _refresh_contract_source_hashes(contract: Any, pom_path: Optional[Path], spec_path: Optional[Path]) -> None:
        """Recompute stored SHA-256 source hashes ONLY after a guard-verified repair/tightening promotion."""
        binding = getattr(contract, "generation_binding", None)
        if binding is None:
            return
        if pom_path is not None and pom_path.exists():
            binding.pom_sha256 = hashlib.sha256(pom_path.read_bytes()).hexdigest()
        if spec_path is not None and spec_path.exists():
            binding.spec_sha256 = hashlib.sha256(spec_path.read_bytes()).hexdigest()

    def _run_and_attach_runtime_bug_audit(self, check_id: str, ab_res: dict, result: Any = None) -> dict:
        """Run zero-token deterministic runtime bug audit, persist runtime_bug_audit.json, and attach to ab_res."""
        from utils.runtime_bug_audit import run_runtime_bug_audit

        target_url = check_id if str(check_id).startswith(("http://", "https://")) else self.base_url
        ev_paths = getattr(result, "evidence_paths", None) or []
        try:
            bug_audit = run_runtime_bug_audit(
                target_url,
                storage_state_path=getattr(self, "storage_state_path", None),
                extra_http_headers=getattr(self, "extra_http_headers", None),
                evidence_paths=ev_paths,
            )
        except Exception as exc:
            bug_audit = {
                "url": target_url,
                "findings": [],
                "summary": {"total": 0, "errors": 0, "warnings": 0, "by_rule": {}},
                "audit_error": str(exc)[:300],
            }
        if not hasattr(self, "_runtime_bug_audits"):
            self._runtime_bug_audits = {}
        self._runtime_bug_audits[check_id] = bug_audit
        ab_res["runtime_bug_audit"] = bug_audit
        if getattr(self, "storage_state_path", None) is not None:
            ab_res["storage_state_used"] = True
        try:
            out_p = self.workspace.output / "runtime_bug_audit.json"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(bug_audit, indent=2), encoding="utf-8")
            run_p = self.run_artifacts / "runtime_bug_audit.json"
            run_p.parent.mkdir(parents=True, exist_ok=True)
            run_p.write_text(json.dumps(bug_audit, indent=2), encoding="utf-8")
        except Exception:
            pass
        return bug_audit

    def _check_compiler_trace_divergence(self, suite: str, check_id: str, contract: Any, result: Any) -> None:
        """Structured diagnostic mapping failing Playwright test step back to FlowExplorer trace action."""
        from utils.naming import get_module_slug
        slug = get_module_slug(check_id)
        trace_path = self.run_artifacts / "handoffs" / f"{slug}_workflow_trace.json"
        handoff_path = self.run_artifacts / "handoffs" / f"{slug}_handoff.json"

        flow_actions = []
        if trace_path.exists():
            try:
                t_data = json.loads(trace_path.read_text(encoding="utf-8"))
                flow_actions = t_data.get("actions", [])
            except Exception:
                pass
        elif handoff_path.exists():
            try:
                h_data = json.loads(handoff_path.read_text(encoding="utf-8"))
                flow_actions = h_data.get("actions", []) or h_data.get("observations", {}).get("actions", [])
            except Exception:
                pass

        if not flow_actions:
            return

        def _extract_real_error() -> str:
            for attr in ("error_log", "error", "runner_error"):
                val = getattr(result, attr, None)
                if val and str(val).strip():
                    return str(val).strip()
            failures = getattr(result, "failures", None) or []
            if isinstance(failures, list) and failures:
                f0 = failures[0]
                if isinstance(f0, dict):
                    msg = f0.get("message") or f0.get("error") or f0.get("reason")
                    if msg and str(msg).strip():
                        return str(msg).strip()
                elif str(f0).strip():
                    return str(f0).strip()
            stderr_txt = getattr(result, "stderr", None)
            if stderr_txt and str(stderr_txt).strip():
                lines = [ln.strip() for ln in str(stderr_txt).splitlines() if ln.strip()]
                if lines:
                    return " | ".join(lines[-3:])[:500]
            verdict_path = self.run_artifacts / "verdict.json"
            if verdict_path.exists():
                try:
                    vd = json.loads(verdict_path.read_text(encoding="utf-8"))
                    for item in (vd.get("outcomes_by_suite") or {}).get(suite, []):
                        if item.get("check_id") == check_id and item.get("error_log"):
                            return str(item["error_log"]).strip()
                    if vd.get("error_log"):
                        return str(vd["error_log"]).strip()
                except Exception:
                    pass
            return "Unknown failure"

        real_error = _extract_real_error()
        failing_step_info = {"error": real_error}
        corresponding_flow_action = None

        if getattr(result, "evidence_paths", None):
            ev_file = Path(result.evidence_paths[0])
            if ev_file.exists():
                try:
                    ev_json = json.loads(ev_file.read_text(encoding="utf-8"))
                    tests = ev_json.get("tests", [])
                    if tests:
                        t = tests[0]
                        failed_asserts = [a for a in t.get("assertions", []) if a.get("failed")]
                        if failed_asserts:
                            fa = failed_asserts[0]
                            failing_step_info = {
                                "type": "assertion",
                                "line": fa.get("line"),
                                "matcher": fa.get("matcher"),
                                "provenance": fa.get("provenance"),
                                "error": fa.get("error") or real_error,
                            }
                            corresponding_flow_action = flow_actions[-1] if flow_actions else None
                        else:
                            failed_acts = t.get("failed_actions", [])
                            if failed_acts:
                                fa = failed_acts[0]
                                failing_step_info = {
                                    "type": "action",
                                    "action": fa.get("action"),
                                    "target": fa.get("target"),
                                    "error": fa.get("error") or real_error,
                                }
                                for act in flow_actions:
                                    if act.get("target", {}).get("name") == fa.get("target"):
                                        corresponding_flow_action = act
                                        break
                                if not corresponding_flow_action and flow_actions:
                                    corresponding_flow_action = flow_actions[0]
                except Exception:
                    pass

        reason_error = real_error
        log.error(
            "COMPILER_TRACE_DIVERGENCE",
            suite=suite,
            check_id=check_id,
            failing_step=failing_step_info,
            flow_action=corresponding_flow_action,
            flow_actions_count=len(flow_actions),
            reason=f"FlowExplorer successfully observed {len(flow_actions)} action(s) with state delta, but compiled spec failed at runtime: {reason_error}",
        )

    # ── Phase 5: Autonomous Root-Cause Triage & Self-Healing PR Engine ────────
    @workspace_scoped
    async def _phase_self_healing(self) -> None:
        """Execute closed-loop zero-token healing on broken locators using mathematical tree distance."""
        from engine.failure_diagnostics import diagnose_failure, save_diagnostic
        from engine.repair_candidates import read_candidate_inventories, observed_name_edit
        from engine.repair_attempts import prepare_observed_repair, retest_repair
        from engine.zero_token_healer import ZeroTokenHealer
        from engine.playwright_runner import execute_suite
        from agents.healer_v2 import ActiveHealer, is_non_locator_matcher_error, load_failure_dom_snapshot
        from agents.self_healing_pr_engine import SelfHealingPREngine
        from utils.repair_integrity import validate_active_healer_patch
        log.info("phase_start", phase="SELF_HEALING_PR_ENGINE")
        engine = SelfHealingPREngine()
        healer = ZeroTokenHealer(confidence_threshold=0.65)
        active_healer = ActiveHealer(base_url=self.base_url)
        if not hasattr(self, "_repair_telemetry"):
            self._repair_telemetry: dict[str, dict] = {}
        suites = {
            "core": {check: self.contracts.get(check) for check in self.discovered_modules},
            "journey": self.journey_contracts,
            "adversarial": self.adversarial_contracts,
            "visual": self.visual_contracts,
        }
        try:
            for suite, contracts in suites.items():
                for check_id, contract in contracts.items():
                    recorded = self._executed_results.get((suite, check_id)) or getattr(contract, "test_results", None)
                    if (recorded and recorded.passed and recorded.run_id == self.run_id
                            and recorded.runner_exit_code is not None and recorded.evidence_paths
                            and not recorded.runner_error
                            and getattr(contract, "status", None) in (LifecycleStatus.PASSED, LifecycleStatus.HEALED)):
                        continue
                    spec = (getattr(getattr(contract, "generated_files", None), "spec_file", None)
                            if suite == "core" else getattr(contract, "spec_file", None))
                    pom_f = (getattr(getattr(contract, "generated_files", None), "pom_file", None)
                             if suite == "core" else None)
                    telemetry_rec = {
                        "zero_token_applied": False,
                        "active_healer_attempts": 0,
                        "active_healer_status": "not_needed",
                        "final_reason": "",
                    }
                    self._repair_telemetry[check_id] = telemetry_rec
                    # Closed-loop Stage 1 (Zero-Token) + Stage 2 (Bounded ActiveHealer) Healing
                    healed_successfully = False
                    telemetry_blocked_reason = ""
                    has_5xx_or_fatal = False
                    failed_net_dicts, js_errs = [], []
                    aria_snapshot_on_fail = ""
                    pw_error_trace = ""
                    if spec and recorded and recorded.evidence_paths and recorded.runner_exit_code is not None:
                        try:
                            report_path = Path(recorded.evidence_paths[0])
                            if report_path.exists():
                                import json as _json
                                exec_payload = _json.loads(report_path.read_text(encoding="utf-8"))
                                net_errs = []
                                for _t in exec_payload.get("tests", []):
                                    for _obs in _t.get("observations", []):
                                        if not aria_snapshot_on_fail and _obs.get("snapshot"):
                                            aria_snapshot_on_fail = str(_obs.get("snapshot") or "")
                                        for _ne in _obs.get("network_errors", []):
                                            if int(_ne.get("status", 0)) >= 400:
                                                failed_net_dicts.append(_ne)
                                            if int(_ne.get("status", 0)) >= 500:
                                                net_errs.append(f"HTTP {_ne.get('status')} {_ne.get('url')}")
                                                has_5xx_or_fatal = True
                                        js_errs.extend(_obs.get("page_errors", []))
                                        if _obs.get("page_errors"):
                                            has_5xx_or_fatal = True
                                        js_errs.extend(
                                            ce for ce in _obs.get("console_errors", [])
                                            if "mixed content" not in ce.lower()
                                            and not (
                                                not net_errs
                                                and (
                                                    "failed to load resource: net::err_" in ce.lower()
                                                    or "failed to load resource: the server responded with a status of 40" in ce.lower()
                                                )
                                            )
                                        )
                                if net_errs or js_errs:
                                    telemetry_blocked_reason = (
                                        f"Runtime telemetry errors detected (network={net_errs[:3]}, console/page={js_errs[:3]}); "
                                        "blocking self-healing to avoid masking a real application regression."
                                    )
                                    log.warning("zero_token_healing_blocked_by_telemetry", check_id=check_id, reason=telemetry_blocked_reason)
                                # Extract exact Playwright failure message + stack from sibling playwright.json
                                pw_json_p = report_path.parent / "playwright.json"
                                if pw_json_p.exists():
                                    try:
                                        pw_data = _json.loads(pw_json_p.read_text(encoding="utf-8", errors="replace"))
                                        err_chunks: list[str] = []
                                        for _su in pw_data.get("suites", []):
                                            for _sp in _su.get("specs", []):
                                                for _to in _sp.get("tests", []):
                                                    for _ro in _to.get("results", []):
                                                        _err = _ro.get("error") or {}
                                                        if _err.get("message") or _err.get("stack"):
                                                            err_chunks.append(
                                                                f"{_err.get('message', '')}\n{_err.get('stack', '')}".strip()
                                                            )
                                        if err_chunks:
                                            pw_error_trace = "\n---\n".join(err_chunks)[:3000]
                                    except Exception:
                                        pass
                            if not pw_error_trace:
                                pw_error_trace = str(getattr(recorded, "runner_error", "") or "")
                            if "APP_REGRESSION" in pw_error_trace or "HTTP 5" in pw_error_trace:
                                has_5xx_or_fatal = True

                            # Stage 1: ZeroTokenHealer (fast deterministic single-name repair)
                            inventories = [] if telemetry_blocked_reason else read_candidate_inventories(self.workspace, Path(spec), report_path, recorded.runner_exit_code)
                            for inv in inventories:
                                broken_loc = inv.attribution.locator_text
                                candidate_nodes = [{"role": c.role, "name": c.name} for c in inv.candidates]
                                heal_match = healer.heal(broken_loc, candidate_nodes)
                                if heal_match:
                                    selected_c = next((c for c in inv.candidates if c.role == heal_match.role and c.name == heal_match.matched_name), None)
                                    if selected_c:
                                        log.info("zero_token_healer_attempting_repair", broken=broken_loc, healed=heal_match.healed_locator, score=heal_match.confidence_score)
                                        prepared = prepare_observed_repair(self.workspace, check_id, Path(spec), report_path, recorded.runner_exit_code, selected_c, use_auth=self.use_auth)
                                        retest_res, _ = await retest_repair(prepared, self.use_auth, fixtures=[])
                                        if retest_res.passed:
                                            log.info("zero_token_healing_verified", check_id=check_id, healed_locator=heal_match.healed_locator)
                                            healed_bytes = observed_name_edit(inv, selected_c)
                                            Path(inv.attribution.target_file).write_bytes(healed_bytes)
                                            self._refresh_contract_source_hashes(
                                                contract,
                                                Path(pom_f) if pom_f else None,
                                                Path(spec) if spec else None,
                                            )
                                            contract.status = LifecycleStatus.HEALED
                                            contract.test_results = retest_res
                                            self._executed_results[(suite, check_id)] = retest_res
                                            contract.save()
                                            healed_successfully = True
                                            telemetry_rec["zero_token_applied"] = True
                                            telemetry_rec["active_healer_status"] = "not_needed"
                                            telemetry_rec["final_reason"] = f"ZeroTokenHealer repaired {broken_loc} -> {heal_match.healed_locator}"
                                            break

                            # Stage 2: Bounded ActiveHealer (max 2 attempts) when Stage 1 could not repair and no 5xx/fatal crash
                            if not healed_successfully:
                                if has_5xx_or_fatal:
                                    telemetry_rec["active_healer_status"] = "skipped_5xx"
                                    telemetry_rec["final_reason"] = telemetry_blocked_reason or "Skipped Stage 2 ActiveHealer due to same-origin 5xx/fatal error"
                                elif pom_f and Path(pom_f).exists() and Path(spec).exists():
                                    pom_path = Path(pom_f)
                                    spec_path = Path(spec)
                                    orig_pom_bytes = pom_path.read_bytes()
                                    orig_spec_bytes = spec_path.read_bytes()
                                    orig_pom_text = orig_pom_bytes.decode("utf-8")
                                    orig_spec_text = orig_spec_bytes.decode("utf-8")
                                    prev_rejection = ""
                                    prev_retest_sig = re.sub(r"\s+", " ", (pw_error_trace or "")[:240]).strip().lower()
                                    healer_start_t = time.monotonic()
                                    healer_max_wall_s = float(os.getenv("QA_HEALER_MAX_WALL_S", "180"))
                                    failure_dom_snapshot = load_failure_dom_snapshot(self.workspace.root)
                                    last_status = "exhausted"
                                    last_reason = "ActiveHealer exhausted 2 repair attempts"
                                    _non_loc, _non_loc_reason = is_non_locator_matcher_error(pw_error_trace)
                                    if _non_loc:
                                        last_status = "skipped_non_locator_error"
                                        last_reason = _non_loc_reason
                                        log.info("active_healer_skipped_non_locator_error", check_id=check_id, reason=_non_loc_reason)
                                    for attempt_idx in (range(0) if _non_loc else range(2)):
                                        elapsed_healer_s = time.monotonic() - healer_start_t
                                        if elapsed_healer_s >= healer_max_wall_s:
                                            last_status = "budget_exceeded"
                                            last_reason = f"ActiveHealer wall-clock budget exceeded ({elapsed_healer_s:.1f}s >= {healer_max_wall_s:.0f}s)"
                                            log.warning("active_healer_budget_exceeded", check_id=check_id, elapsed_s=round(elapsed_healer_s, 1), cap_s=healer_max_wall_s)
                                            break
                                        telemetry_rec["active_healer_attempts"] = attempt_idx + 1
                                        proposal = await active_healer.propose_pom_patch(
                                            module=check_id,
                                            error_trace=pw_error_trace,
                                            aria_snapshot=aria_snapshot_on_fail,
                                            broken_pom=orig_pom_text,
                                            spec_code=orig_spec_text,
                                            attempt=attempt_idx,
                                            previous_rejection=prev_rejection,
                                            failure_dom_snapshot=failure_dom_snapshot,
                                        )
                                        if not proposal or (not proposal.get("fixed_pom") and not proposal.get("fixed_spec")):
                                            last_status = "exhausted"
                                            last_reason = "ActiveHealer returned empty proposal"
                                            continue
                                        cand_pom = proposal.get("fixed_pom") or orig_pom_text
                                        cand_spec = proposal.get("fixed_spec") or orig_spec_text
                                        ok_guard, guard_reason = validate_active_healer_patch(
                                            before_pom=orig_pom_text,
                                            after_pom=cand_pom,
                                            before_spec=orig_spec_text,
                                            after_spec=cand_spec,
                                            pom_path=pom_path,
                                            spec_path=spec_path,
                                        )
                                        if not ok_guard:
                                            prev_rejection = guard_reason
                                            last_status = "rejected_ast" if guard_reason.startswith("rejected_ast") else "rejected_integrity"
                                            last_reason = guard_reason
                                            log.warning("active_healer_patch_rejected", check_id=check_id, attempt=attempt_idx + 1, reason=guard_reason)
                                            continue
                                        # Retest candidate POM + optional spec via execute_suite; restore both on failure
                                        pom_path.write_text(cand_pom, encoding="utf-8")
                                        if cand_spec != orig_spec_text:
                                            spec_path.write_text(cand_spec, encoding="utf-8")
                                        try:
                                            retest_timeout_s = min(90.0, max(15.0, healer_max_wall_s - (time.monotonic() - healer_start_t)))
                                            retest_map = await execute_suite(
                                                {check_id: spec_path},
                                                suite,
                                                self.run_id,
                                                self.workspace.root,
                                                self.base_url,
                                                self.use_auth,
                                                self.headless,
                                                timeout=retest_timeout_s,
                                                storage_state_path=getattr(self, "storage_state_path", None),
                                                extra_http_headers=getattr(self, "extra_http_headers", None),
                                            )
                                            retest_res = retest_map.get(check_id)
                                        except Exception as rt_exc:
                                            retest_res = None
                                            prev_rejection = f"Retest crashed: {rt_exc}"
                                        if retest_res and retest_res.passed and not retest_res.runner_error:
                                            self._refresh_contract_source_hashes(contract, pom_path, spec_path)
                                            contract.status = LifecycleStatus.HEALED
                                            contract.test_results = retest_res
                                            self._executed_results[(suite, check_id)] = retest_res
                                            contract.save()
                                            healed_successfully = True
                                            last_status = "repaired"
                                            last_reason = proposal.get("thought") or "ActiveHealer repaired POM/spec and passed retest"
                                            import difflib as _difflib
                                            if cand_pom != orig_pom_text:
                                                telemetry_rec["pom_unified_diff"] = "".join(
                                                    _difflib.unified_diff(
                                                        orig_pom_text.splitlines(keepends=True),
                                                        cand_pom.splitlines(keepends=True),
                                                        fromfile=f"a/{pom_path.name}",
                                                        tofile=f"b/{pom_path.name}",
                                                    )
                                                )
                                            if cand_spec != orig_spec_text:
                                                telemetry_rec["spec_unified_diff"] = "".join(
                                                    _difflib.unified_diff(
                                                        orig_spec_text.splitlines(keepends=True),
                                                        cand_spec.splitlines(keepends=True),
                                                        fromfile=f"a/{spec_path.name}",
                                                        tofile=f"b/{spec_path.name}",
                                                    )
                                                )
                                            log.info("active_healer_repair_verified", check_id=check_id, attempt=attempt_idx + 1)
                                            break
                                        else:
                                            pom_path.write_bytes(orig_pom_bytes)
                                            if cand_spec != orig_spec_text:
                                                spec_path.write_bytes(orig_spec_bytes)
                                            last_status = "exhausted"
                                            last_reason = str(getattr(retest_res, "runner_error", "") or "Retest failed after ActiveHealer patch")
                                            prev_rejection = f"Retest failed: {last_reason}"
                                            cur_retest_sig = re.sub(r"\s+", " ", last_reason[:240]).strip().lower()
                                            if cur_retest_sig and cur_retest_sig == prev_retest_sig:
                                                log.warning("active_healer_identical_error_bailout", check_id=check_id, attempt=attempt_idx + 1)
                                                break
                                            if cur_retest_sig:
                                                prev_retest_sig = cur_retest_sig
                                    telemetry_rec["active_healer_status"] = last_status
                                    telemetry_rec["final_reason"] = last_reason

                            # Gate repaired core contracts through --verify-ablation before allowing exit 0
                            if healed_successfully and self.verify_ablation and suite == "core":
                                from validators.action_ablation import run_action_ablation
                                from validators.run_budget import evaluate_mutation_score_threshold
                                from validators.report_exporters import write_ci_reports

                                _spec_p = Path(spec)
                                _pom_p = Path(pom_f) if pom_f and Path(pom_f).exists() else None
                                _cand_ir = _spec_p.parent.parent / "ir" / f"{_spec_p.name.removesuffix('.spec.ts')}.test_plan_ir.json"
                                ab_res = run_action_ablation(
                                    _spec_p,
                                    _pom_p,
                                    normal_passed=True,
                                    env_extra={
                "BASE_URL": self.base_url,
                "PLAYWRIGHT_BASE_URL": self.base_url,
                "QA_WORKSPACE_OUTPUT": str(self.workspace.output),
                **({"NO_AUTH": "1", "USE_AUTH": "0"} if not self.use_auth else {}),
            },
                                    ir_path=_cand_ir if _cand_ir.exists() else None,
                                    storage_state_path=getattr(self, "storage_state_path", None),
                                    run_id_prefix=self.run_id_prefix,
                                    setup_cmd=self.setup_cmd,
                                    teardown_cmd=self.teardown_cmd,
                                    ablation_mode=self.ablation_mode,
                                    max_mutations=self.max_mutations,
                                    ablation_workers=self.ablation_workers,
                                    serialize_hooks=self.serialize_hooks,
                                    budget_tracker=self.budget_tracker,
                                    extra_http_headers=getattr(self, "extra_http_headers", None),
                                )
                                _thresh = evaluate_mutation_score_threshold(ab_res.get("mutation_score"), self.min_mutation_score)
                                ab_res["mutation_score_threshold"] = _thresh
                                if _thresh["enforced"] and not _thresh["passed"]:
                                    ab_res["verdict"] = "SURVIVED"
                                if int(ab_res.get("survived_count") or 0) > 0 and int(ab_res.get("infra_error_count") or 0) == 0 and ab_res.get("verdict") != "APP_REGRESSION":
                                    ab_res, _ = await self._run_one_shot_ablation_tightener(
                                        suite=suite,
                                        check_id=check_id,
                                        contract=contract,
                                        result=self._executed_results.get((suite, check_id)),
                                        spec_p=_spec_p,
                                        pom_p=_pom_p,
                                        ir_path=_cand_ir if _cand_ir.exists() else None,
                                        ab_res=ab_res,
                                        aria_snapshot=aria_snapshot_on_fail,
                                    )
                                if not hasattr(self, "_ablation_verdicts"):
                                    self._ablation_verdicts = {}
                                if not hasattr(self, "_ablation_reports"):
                                    self._ablation_reports = {}
                                self._ablation_verdicts[(suite, check_id)] = ab_res.get("verdict", "ERROR")
                                self._ablation_reports[(suite, check_id)] = ab_res
                                self._run_and_attach_runtime_bug_audit(check_id, ab_res, self._executed_results.get((suite, check_id)))
                                ab_out = self.workspace.output / "ablation_report.json"
                                ab_out.parent.mkdir(parents=True, exist_ok=True)
                                ab_out.write_text(json.dumps(ab_res, indent=2, default=str), encoding="utf-8")
                                if self.report_md or self.report_junit or self.report_sarif:
                                    write_ci_reports(
                                        ab_res,
                                        report_md=self.report_md,
                                        report_junit=self.report_junit,
                                        report_sarif=self.report_sarif,
                                    )
                        except Exception as heal_err:
                            log.warning("zero_token_healing_attempt_failed", check_id=check_id, error=str(heal_err))
                            telemetry_rec["final_reason"] = str(heal_err)
                    if healed_successfully:
                        continue
                    # Suppress false incident escalation for newly synthesized tests whose qualification was incomplete
                    from schemas import QualificationStatus
                    qual_status = getattr(contract, "qualification_status", None)
                    golden_baseline = getattr(contract, "golden_baseline", None)
                    err_msg = str(getattr(recorded, "runner_error", "") or "")
                    is_certified = (qual_status == QualificationStatus.CERTIFIED and golden_baseline is not None)
                    if (
                        not is_certified
                        or qual_status in (QualificationStatus.DRAFT, QualificationStatus.PROBATION, QualificationStatus.CAPABILITY_GAP, QualificationStatus.UNVERIFIED_FAIL)
                        or "generation qualification incomplete" in err_msg.lower()
                        or "unverified" in str(getattr(contract, "status", "")).lower()
                        or "gap" in str(getattr(contract, "status", "")).lower()
                    ):
                        log.info("suppressing_incident_for_unverified_generation", check_id=check_id, qual_status=str(qual_status))
                        continue
                    diagnostic = diagnose_failure(self.workspace, suite, check_id,
                                                  Path(spec) if spec else None, recorded)
                    diagnostic_path = save_diagnostic(self.workspace, diagnostic)
                    context = f"{suite}/{check_id}"
                    incident_reason = telemetry_blocked_reason or diagnostic.reason
                    analysis = TriageAnalysisModel(
                        module=context, module_slug=get_module_slug(context),
                        test_title=f"{suite}: {check_id}", root_cause=FailureRootCause.UNKNOWN,
                        stack_trace_snippet=incident_reason, confidence_score=0.0,
                        healing_strategy="RETAIN_FAILURE_AWAIT_OBSERVATION",
                        diagnostic_evidence_path=str(diagnostic_path),
                        failed_network_requests=failed_net_dicts,
                        console_errors=js_errs)
                    incident = engine.emit_incident_report(context, analysis, incident_reason)
                    pr = SelfHealingPRContract(
                        pr_id="incident_" + uuid4().hex, module=context, module_slug=get_module_slug(context),
                        root_cause=FailureRootCause.UNKNOWN, triage_analysis=analysis,
                        status=LifecycleStatus.ESCALATED, pr_summary_path=str(incident),
                        verification_logs=incident_reason)
                    pr.save()
                    self.pr_contracts[f"{suite}:{check_id}"] = pr
            if getattr(self, "_repair_telemetry", None):
                rt_path = self.workspace.output / "repair_telemetry.json"
                rt_path.parent.mkdir(parents=True, exist_ok=True)
                rt_path.write_text(json.dumps(self._repair_telemetry, indent=2), encoding="utf-8")
            log.info("phase_done", phase="SELF_HEALING_PR_ENGINE", incidents=len(self.pr_contracts))
        except Exception as exc:
            self._pipeline_error = (self._pipeline_error + "\nFailure diagnosis unavailable: "
                                    + type(exc).__name__).strip()
            log.error("failure_diagnosis_error", error_type=type(exc).__name__)
    # ── Phase 6: Compliance Reporting ────────────────────────────────────────
    @workspace_scoped
    async def _phase_reporter(self) -> None:
        """
        Directly builds report.html and RTM.pdf from all qa-artifacts contracts.
        """
        log.info("phase_start", phase="REPORTER")
        from report_generator import ReportGenerator
        if self.verdict is None:
            raise ValueError("Finalize the verdict before reporting")
        reporter = ReportGenerator(event_stream=None)
        report = reporter.render_from_verdict(self.verdict)
        from utils.pdf_generator import generate_pdf_report
        pdf = artifact_path("output/Requirements_Traceability_Matrix.pdf")
        pdf_generated = await generate_pdf_report(str(report), str(pdf))
        if pdf_generated and (not pdf.is_file() or pdf.stat().st_size == 0):
            raise ValueError("PDF report was not produced")
        log.info("phase_done", phase="REPORTER")
    @workspace_scoped
    async def _finalize_run(self) -> int:
        """One verdict drives every final artifact, including early-abort reports."""
        code = self._evaluate_exit_code()
        try:
            self.workspace.owned(self.workspace.output)
        except ValueError:
            # A rejected foreign workspace cannot receive our reports or deletions.
            log.error("final_report_workspace_rejected", run_id=self.run_id)
            return 2
        outputs = [artifact_path("output") / name for name in (
            "report.html", "report_state.json", "Requirements_Traceability_Matrix.pdf")]
        try:
            for path in outputs:
                path.unlink(missing_ok=True)
            from engine.run_reports import invalidate_publication, publish_run_report
            invalidate_publication(self.workspace)
            await asyncio.wait_for(self._phase_reporter(), timeout=TIMEOUT_REPORTER)
            publish_run_report(self.workspace)
        except asyncio.CancelledError:
            from engine.run_reports import invalidate_publication
            invalidate_publication(self.workspace)
            self._pipeline_error = (self._pipeline_error + "\nFinal reporting cancelled").strip()
            self._evaluate_exit_code()
            raise
        except Exception as exc:
            from engine.run_reports import invalidate_publication, publish_run_report
            invalidate_publication(self.workspace)
            self._pipeline_error = (self._pipeline_error + "\nFinal reporting failed: "
                                    + type(exc).__name__).strip()
            code = self._evaluate_exit_code()
            for path in outputs:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    log.error("stale_final_report_removal_failed", run_id=self.run_id)
            # Retain an honest HTML/JSON diagnostic if PDF or publication failed.
            try:
                from report_generator import ReportGenerator
                ReportGenerator().render_from_verdict(self.verdict)
                publish_run_report(self.workspace, diagnostic=True)
            except Exception:
                log.error("final_diagnostic_report_failed", run_id=self.run_id)
        return code
    # ── Phase 6: Deterministic Process Exit Code Evaluation ──────────────────
    def _final_core_generation_error(self, module, contract) -> str:
        """Recheck the owned generation contract before qualifying runtime evidence."""
        from engine.pipeline_context import PipelineContext
        from utils.assertion_policy import (
            inspect_assertions,
            inspect_outcome_assertion_coverage,
            inspect_requirement_coverage,
        )
        if contract is not None and not hasattr(contract, "implement") and not hasattr(contract, "generation_binding"):
            return ""
        try:
            context = PipelineContext.load(module)
            if context is None:
                return "Final requirement oracle unavailable"
            requirements = context.requirement_records()
            if not contract or not contract.generated_files or not contract.generation_binding:
                return "Final generation binding unavailable"
            if (contract.implement.status != "complete" or not contract.ast_validation
                    or not contract.ast_validation.passed or contract.ast_validation.exit_code != 0):
                return "Final generation gates incomplete"
            pom, spec = get_pom_path(module), get_spec_path(module)
            self.workspace.owned(pom)
            self.workspace.owned(spec)
            if (pom.resolve() != Path(contract.generated_files.pom_file).resolve()
                    or spec.resolve() != Path(contract.generated_files.spec_file).resolve()):
                return "Final generated paths contradict owned artifacts"
            binding = contract.generation_binding
            fingerprint = self._generation_fingerprint(self._generation_scenario(contract, module, requirements))
            if (binding.input_sha256 != fingerprint
                    or binding.pom_sha256 != hashlib.sha256(pom.read_bytes()).hexdigest()
                    or binding.spec_sha256 != hashlib.sha256(spec.read_bytes()).hexdigest()):
                return "Final generation inputs or source bytes changed"
            manifest = inspect_assertions(spec.read_bytes().decode("utf-8"))
            if not manifest.get("quality_passed") or not inspect_requirement_coverage(requirements, manifest)["passed"]:
                return "Final declared requirement coverage unavailable"
            observations = contract.dom_observation.get("workflow_observations", {})
            if observations and observations.get("outcome_tracker"):
                tracker = observations["outcome_tracker"]
                outcomes = tracker.get("outcomes", [])
                runtime = contract.test_results
                runtime_passed = bool(runtime and runtime.passed and runtime.fail_count == 0
                                      and runtime.test_count > 0 and runtime.assertions_executed > 0)
                ablation_verdict = getattr(self, "_ablation_verdicts", {}).get(("core", module))
                if getattr(self, "verify_ablation", False) and runtime_passed and ablation_verdict in ("SURVIVED", "ERROR", "INFRA_ERROR", "APP_REGRESSION"):
                    return f"Final workflow action ablation failed closed: verdict={ablation_verdict}"
                if getattr(self, "fail_on_app_bugs", False):
                    _bug_audit = getattr(self, "_runtime_bug_audits", {}).get(module) or {}
                    _bug_errs = int((_bug_audit.get("summary") or {}).get("errors") or 0)
                    if _bug_errs > 0:
                        return f"Runtime bug audit detected {_bug_errs} error-level application defect(s)"
                coverage = inspect_requirement_coverage(requirements, manifest)
                outcome_coverage = inspect_outcome_assertion_coverage(
                    spec.read_bytes().decode("utf-8"), outcomes, manifest, ablation_verdict=ablation_verdict)
                if (tracker.get("version") != 1 or not outcomes or not runtime_passed
                        or not coverage.get("passed")
                        or not outcome_coverage.get("passed")
                        or any(not item.get("action_sequences") for item in outcomes)):
                    problems = outcome_coverage.get("errors", []) or tracker.get("unverified", [])
                    return "Final workflow outcome coverage incomplete: " + "; ".join(map(str, problems))
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
            return "Final generation qualification unavailable"
        return ""
    @workspace_scoped
    def _evaluate_exit_code(self) -> int:
        """Aggregate every required suite using only current-run execution evidence."""
        inventories = {
            "core": list(self.discovered_modules),
            "journey": list(self.journey_contracts),
            "adversarial": list(self.adversarial_contracts),
            "visual": list(self.visual_contracts),
            "cleanup": list(self.required_cleanup_checks),
        }
        contracts_by_suite = {
            "core": self.contracts, "journey": self.journey_contracts,
            "adversarial": self.adversarial_contracts, "visual": self.visual_contracts,
        }
        records = list(self.check_results)
        if "cleanup" in self.required_suites:
            from engine.cleanup_evidence import read_cleanup_results
            for plan, report in getattr(self, "_cleanup_plans", {}).values():
                if plan.checks:
                    records.extend(read_cleanup_results(plan, report or self.run_artifacts / "__missing_cleanup_report__",
                                                        self.run_artifacts))
        for suite, contracts in contracts_by_suite.items():
            if suite not in self.required_suites:
                continue
            for check_id in inventories[suite]:
                contract = contracts.get(check_id)
                result = self._executed_results.get((suite, check_id)) or (contract.test_results if contract else None)
                if result and result.runner_exit_code is not None and result.evidence_paths:
                    from engine.execution_evidence import read_execution_results
                    path = (contract.generated_files.spec_file if suite == "core" and contract and contract.generated_files
                            else getattr(contract, "spec_file", None))
                    if path:
                        # Healing agents cannot rewrite recorded results or reviewed assertion source.
                        result = read_execution_results(Path(result.evidence_paths[0]), Path(path),
                                                        self.run_id, result.runner_exit_code)
                outcome = TerminalOutcome.UNVERIFIED
                error = "No current-run execution evidence"
                impl = getattr(contract, "implement", None)
                if (suite == "core" and contract and impl and getattr(impl, "status", None) == "blocked"
                        and getattr(impl, "error_log", None) in {"REQUIREMENT_ORACLE_UNAVAILABLE", "GENERATION_INPUT_UNAVAILABLE"}):
                    outcome, error = TerminalOutcome.BLOCKED, impl.error_log
                elif result and result.run_id == self.run_id:
                    if result.runner_error:
                        outcome, error = TerminalOutcome.ERROR, result.runner_error
                    elif result.skip_count:
                        outcome, error = TerminalOutcome.SKIPPED, "Required tests were skipped"
                    elif result.unverified_count:
                        outcome, error = TerminalOutcome.UNVERIFIED, "Required checks lack attested behavioral assertions"
                    elif result.test_count == 0:
                        outcome, error = TerminalOutcome.SKIPPED, "No tests executed"
                    elif result.fail_count > 0 and result.exit_code == 1:
                        outcome, error = TerminalOutcome.FAILED, "Executed check failed; defect attribution pending"
                    elif result.exit_code != 0:
                        outcome, error = TerminalOutcome.ERROR, "Runner exited without attributable check failure"
                    elif (result.passed and result.pass_count == result.test_count
                          and result.fail_count == 0
                          and contract.status in (LifecycleStatus.PASSED, LifecycleStatus.HEALED)):
                        outcome, error = TerminalOutcome.PASSED, ""
                    else:
                        outcome, error = TerminalOutcome.ERROR, "Inconsistent execution counts or lifecycle state"
                if suite == "core" and outcome in (TerminalOutcome.PASSED, TerminalOutcome.FAILED):
                    generation_error = self._final_core_generation_error(check_id, contract)
                    if generation_error:
                        outcome, error = TerminalOutcome.UNVERIFIED, generation_error
                        if result and result.fail_count:
                            error += f"; recorded assertion failures: {result.fail_count} (generation qualification incomplete)"
                ev_paths = list(result.evidence_paths) if result else []
                ab_rep = getattr(self, "_ablation_report_paths", {}).get((suite, check_id))
                if ab_rep and ab_rep not in ev_paths:
                    ev_paths.append(ab_rep)
                records.append(CheckResult(
                    suite=suite, check_id=check_id, outcome=outcome,
                    tests_executed=max(0, result.test_count - result.skip_count) if result else 0,
                    assertions_executed=result.assertions_executed if result else 0,
                    evidence_paths=ev_paths, error_log=error,
                ))
        required = {suite: inventories[suite] for suite in self.required_suites}
        for index, gap in enumerate(getattr(self, "discovery_gaps", [])):
            check_id = f"__mapping_gap_{index}__:{gap.module}"
            required.setdefault("core", []).append(check_id)
            records.append(CheckResult(suite="core", check_id=check_id,
                                       outcome=TerminalOutcome.UNVERIFIED, error_log=gap.reason))
        if getattr(self, "_auth_blocked", False):
            required.setdefault("core", []).append("__authentication__")
            records.append(CheckResult(
                suite="core", check_id="__authentication__", outcome=TerminalOutcome.BLOCKED,
                error_log="Authentication requested; no usable authenticated session established"))
        if self._pipeline_error:
            required.setdefault("core", []).append("__pipeline__")
            records.append(CheckResult(suite="core", check_id="__pipeline__",
                                       outcome=TerminalOutcome.ERROR, error_log=self._pipeline_error))
        self.verdict = aggregate_verdict(self.run_id, required, records, self.run_artifacts)
        try:
            self._persist_verdict()
        except Exception as exc:
            # Persistence is part of the acceptance contract: never return an unrecorded pass.
            self.verdict.exit_code = 2
            self.verdict.failed_at = datetime.now(timezone.utc).isoformat()
            self.verdict.error_log += "\nVerdict persistence failed: " + type(exc).__name__
            self.verdict.outcomes_by_suite.setdefault("core", []).append(CheckResult(
                suite="core", check_id="__persistence__", outcome=TerminalOutcome.ERROR,
                error_log="Verdict persistence failed"))
            self.verdict.counts["ERROR"] += 1
            log.error("verdict_persistence_failed", run_id=self.run_id, error_type=type(exc).__name__)
            print(f"[INCOMPLETE] Verdict persistence failed. Run {self.run_id}; exit 2.")
            return 2
        print(f"[VERDICT] Run {self.run_id}: {self.verdict.counts}; exit {self.verdict.exit_code}")
        print(f"Evidence: {self.run_artifacts / 'verdict.json'}")
        return self.verdict.exit_code
    @workspace_scoped
    def _persist_verdict(self) -> None:
        from engine.db_state import QAStateDatabase
        owner = current_workspace()
        if owner:
            owner.prepare()
        self.run_artifacts.mkdir(parents=True, exist_ok=True)
        target = self.run_artifacts / "verdict.json"
        staged = self.run_artifacts / f".{uuid4().hex}.tmp"
        try:
            # SQLite is scoped to this run; handoff isolation is a separate migration.
            QAStateDatabase(self.run_artifacts / "run_state.db").save_run_verdict(
                self.verdict.model_dump(mode="json"))
            staged.write_text(self.verdict.model_dump_json(indent=2), encoding="utf-8")
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    # ── Orchestrator Main Runner ─────────────────────────────────────────────
    @workspace_scoped
    async def run(self) -> int:
        self._register_signals()
        try:
            self._clean_stale_artifacts()
            self._stage_workflow_input()
            log.info(
                "pipeline_start",
                url=self.base_url,
                prd=str(self.prd_path),
                concurrency=self.concurrency,
                storage_state_used=self.storage_state_path is not None,
            )
            # Preflight: Deterministic seed hook before Explorer
            if getattr(self, "seed_cmd", None):
                try:
                    seed_proc = subprocess.run(
                        self.seed_cmd,
                        shell=True,
                        timeout=getattr(self, "seed_timeout", 120),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if seed_proc.returncode != 0:
                        log.error("seed_cmd_failed", returncode=seed_proc.returncode, stderr=(seed_proc.stderr or "")[:400])
                        self._pipeline_error = f"Seed command failed with exit code {seed_proc.returncode}"
                        await self._finalize_run()
                        return 2
                except subprocess.TimeoutExpired:
                    log.error("seed_cmd_timeout", timeout_s=getattr(self, "seed_timeout", 120))
                    self._pipeline_error = f"Seed command timed out after {getattr(self, 'seed_timeout', 120)}s"
                    await self._finalize_run()
                    return 2
            # Preflight: Auth validation
            if self.use_auth:
                auth_ok = await self._validate_auth_before_pipeline()
                if not auth_ok:
                    self._auth_blocked = True
                    log.error("pipeline_aborted", reason="Auth validation failed")
                    self._pipeline_error = "Authentication prerequisite unavailable"
                    return await self._finalize_run()
            # Phase 1: Discovery
            if not await self._phase_discovery():
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Phase 2: Exploration
            await self._phase_explorer()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Phase 2b: Hybrid API Fixtures & Data Teardown Synthesis
            await self._phase_api_fixtures()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Phase 3: Core Surgeon Codegen (Synthesizes POM and Core specs)
            if not await self._phase_surgeon():
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Generate secondary suites (journey, adversarial, visual) only if requested.
            coros = []
            if "journey" in self.required_suites:
                coros.append(self._phase_journey_graph())
            if "adversarial" in self.required_suites:
                coros.append(self._phase_adversarial())
            if "visual" in self.required_suites:
                coros.append(self._phase_visual_perception())
            if coros:
                log.info("phase_start", phase="PARALLEL_SUITE_GENERATION", suites=[s for s in ("journey", "adversarial", "visual") if s in self.required_suites])
                results = await asyncio.gather(*coros, return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception):
                        log.error("parallel_suite_generation_error", error=str(res))
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Phase 4: Auditor
            await self._phase_auditor()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
            # Phase 5: Autonomous Root-Cause Triage & Self-Healing PR Engine
            await self._phase_self_healing()
            if self._cancelled:
                self._pipeline_error = "Pipeline stopped before required execution completed"
                return await self._finalize_run()
        except Exception as exc:
            import traceback
            log.error("pipeline_crashed", error=str(exc), trace=traceback.format_exc())
            self._pipeline_error = "Pipeline crash: " + type(exc).__name__
            return await self._finalize_run()
        finally:
            if getattr(self, "teardown_cmd", None):
                try:
                    subprocess.run(
                        self.teardown_cmd,
                        shell=True,
                        timeout=getattr(self, "seed_timeout", 120),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                except Exception as td_err:
                    log.warning("teardown_cmd_error", error=str(td_err))
        # Phase 6: Deterministic Exit Gatekeeper
        return await self._finalize_run()
def main():
    parser = argparse.ArgumentParser(description="Deterministic File-Based QA Pipeline Orchestrator v5")
    intent = parser.add_mutually_exclusive_group(required=True)
    intent.add_argument("--prd", help="Path to PRD PDF or text file")
    intent.add_argument("--workflow", help="Plain-language workflow to test (maximum 64KB UTF-8)")
    intent.add_argument("--pr-diff", help="Path to git diff or patch file to catch regressions")
    intent.add_argument("--suite", help="Path to multi-goal suite manifest JSON for parallel execution")
    intent.add_argument("--contract", help="Path to user-authored YAML/JSON TestContract (implies --engine v4)")
    parser.add_argument("--engine", choices=["v3", "v4"], default="v3",
                        help="Execution engine: v3 (default) or v4 (single-source TestContract + Scoped TAO + XRayObserver)")
    parser.add_argument("--emit-style", choices=["idiomatic", "pom"], default="idiomatic",
                        help="Codegen style under --engine v4: idiomatic (default standalone test.step) or pom")
    parser.add_argument("--suite-workers", type=int, default=None, help="Bounded parallel worker count for --suite runs")
    parser.add_argument("--url", required=False, help="Base URL of application under test")
    parser.add_argument("--run-id", help="Fresh canonical 32-character hex run identity")
    parser.add_argument("--concurrency", type=int, default=1, help="Concurrent explorer limit")
    parser.add_argument("--no-auth", action="store_true", default=False, help="Disable authentication requirement")
    parser.add_argument("--use-auth", action="store_true", default=False, help="Explicitly enable authentication requirement")
    parser.add_argument("--storage-state", help="Path to Playwright storageState JSON file for authenticated sessions")
    parser.add_argument("--auth-profile", help="Named saved auth profile under .auth/<name>.json to load before navigation")
    parser.add_argument("--save-auth-profile", help="Persist authenticated Playwright storageState to .auth/<name>.json after login workflow succeeds")
    parser.add_argument("--extra-http-headers", help="JSON object string or UTF-8 JSON file path of extra HTTP headers")
    parser.add_argument("--run-id-prefix", help="Optional prefix for per-run ABLATION_RUN_ID isolation")
    parser.add_argument("--seed-cmd", help="Optional shell command run before Explorer (non-zero or timeout aborts with exit 2)")
    parser.add_argument("--seed-timeout", type=int, default=120, help="Timeout in seconds for --seed-cmd / run-level --teardown-cmd (default 120)")
    parser.add_argument("--setup-cmd", help="Optional shell command run before baseline and each ablated run")
    parser.add_argument("--teardown-cmd", help="Optional shell command run after baseline and each ablated run (and in run finally)")
    parser.add_argument("--reset-state-cmd", help="Optional shell command run after Explorer, before baseline replay, and before each ablation mutant (also reads QA_RESET_STATE_CMD)")
    parser.add_argument("--headed", action="store_true", default=False, help="Run browser in headed mode")
    parser.add_argument("--force-codegen", action="store_true", default=False, help="Force regeneration of specs and journeys")
    parser.add_argument("--compiler", choices=["v2", "v3"], default="v2",
                        help="IR compiler version: v2 (default deterministic) or v3 (grounded single-shot LLM + strict validator)")
    parser.add_argument("--verify-ablation", action="store_true", default=False, help="Run action ablation check on passing specs")
    parser.add_argument("--ablation-mode", choices=["coarse", "single_action", "all"], default="coarse",
                        help="Ablation granularity: coarse (default), single_action, or all")
    parser.add_argument("--max-mutations", type=int, default=None, help="Optional cap on single-action mutations")
    parser.add_argument("--max-repair-rounds", type=int, default=2, help="Bounded post-generation self-correction rounds under --engine v4 (default: 2)")
    parser.add_argument("--ablation-workers", type=int, default=1, help="Parallel worker count for ablation (>= 1)")
    parser.add_argument("--serialize-hooks", action="store_true", default=False,
                        help="Serialize setup_cmd/teardown_cmd across parallel workers with a lock")
    parser.add_argument("--pr-diff-base", help="Git base ref for PR-diff spec filtering (e.g. origin/main)")
    parser.add_argument("--pr-diff-files", help="Comma-separated changed files override for PR-diff spec filtering")
    parser.add_argument("--flaky-retries", type=int, default=0, help="Bounded retries for flaky baseline failures")
    parser.add_argument("--quarantine-file", default="qa-artifacts/quarantine.json", help="Path to JSON flakiness quarantine ledger")
    parser.add_argument("--report-md", help="Write PR-comment Markdown summary to PATH")
    parser.add_argument("--report-junit", help="Write JUnit XML report to PATH")
    parser.add_argument("--report-sarif", help="Write SARIF v2.1.0 report to PATH")
    parser.add_argument("--max-wall-seconds", type=float, default=None, help="Optional wall-clock budget in seconds")
    parser.add_argument("--max-llm-tokens", type=int, default=None, help="Optional LLM token budget")
    parser.add_argument("--min-mutation-score", type=float, default=None, help="Fail CI if mutation_score < FLOAT (0.0-1.0)")
    parser.add_argument("--fail-on-app-bugs", action="store_true", default=False, help="Fail CI (non-zero exit) if deterministic runtime bug audit finds error-level defects")
    parser.add_argument("--suites", nargs="+", choices=["core", "journey", "adversarial", "visual", "cleanup"],
                        help="Select required suites to execute and evaluate (default: core for workflow runs, or all suites)")
    args = parser.parse_args()
    os.environ["QA_COMPILER_VERSION"] = getattr(args, "compiler", "v2") or "v2"
    if args.engine == "v4" or args.contract:
        from utils.v4_contract_compiler import run_v4_pipeline

        if not args.contract and not args.url:
            parser.error("--url is required for --engine v4 unless --contract provides start_url")
        use_auth_v4 = True if (args.use_auth or args.auth_profile or (args.storage_state and not args.save_auth_profile)) else (not args.no_auth if args.no_auth else False)
        v4_exit, v4_summary = asyncio.run(
            run_v4_pipeline(
                base_url=args.url,
                workflow=args.workflow,
                contract_path=args.contract,
                reset_state_cmd=args.reset_state_cmd,
                headless=not args.headed,
                verify_ablation=args.verify_ablation,
                max_mutations=args.max_mutations,
                use_auth=use_auth_v4,
                run_id=args.run_id,
                emit_style=args.emit_style,
                max_repair_rounds=args.max_repair_rounds,
                auth_profile=args.auth_profile,
                save_auth_profile=args.save_auth_profile,
                storage_state_path=args.storage_state,
            )
        )
        print(json.dumps(v4_summary, indent=2))
        sys.exit(v4_exit)
    if args.suite:
        from utils.suite_runner import run_suite

        fwd: list[str] = []
        if args.verify_ablation:
            fwd.append("--verify-ablation")
        if args.ablation_mode:
            fwd.extend(["--ablation-mode", args.ablation_mode])
        if getattr(args, "compiler", None):
            fwd.extend(["--compiler", args.compiler])
        if args.max_mutations is not None:
            fwd.extend(["--max-mutations", str(args.max_mutations)])
        if args.ablation_workers:
            fwd.extend(["--ablation-workers", str(args.ablation_workers)])
        if args.serialize_hooks:
            fwd.append("--serialize-hooks")
        if args.fail_on_app_bugs:
            fwd.append("--fail-on-app-bugs")
        if args.seed_timeout != 120:
            fwd.extend(["--seed-timeout", str(args.seed_timeout)])
        try:
            suite_exit, suite_summary = run_suite(
                args.suite,
                workers=args.suite_workers,
                extra_cli_args=fwd,
                report_md=args.report_md,
                report_sarif=args.report_sarif,
            )
            print(json.dumps(suite_summary, indent=2))
            sys.exit(suite_exit)
        except ValueError as suite_err:
            print(json.dumps({"error": "INVALID_SUITE_MANIFEST", "message": str(suite_err)}), file=sys.stderr)
            sys.exit(2)
    if not args.url:
        parser.error("--url is required unless --suite is provided")
    if args.ablation_workers < 1:
        parser.error("--ablation-workers must be >= 1")
    if args.min_mutation_score is not None and not (0.0 <= args.min_mutation_score <= 1.0):
        parser.error("--min-mutation-score must be between 0.0 and 1.0")
    if args.no_auth and args.storage_state:
        parser.error("--no-auth and --storage-state are mutually exclusive")
    pr_diff_files_list = [f.strip() for f in (args.pr_diff_files or "").split(",") if f.strip()]
    if args.pr_diff_base or pr_diff_files_list:
        from validators.pr_diff_filter import filter_specs_by_changed_files, get_changed_files
        from validators.report_exporters import write_ci_reports
        changed = pr_diff_files_list if pr_diff_files_list else get_changed_files(args.pr_diff_base, Path.cwd())
        existing_specs = list(Path("output/tests").glob("*.spec.ts")) if Path("output/tests").exists() else []
        if existing_specs:
            diff_res = filter_specs_by_changed_files(existing_specs, changed, Path.cwd(), base_ref=args.pr_diff_base or "")
            if not diff_res["selected_specs"] and not diff_res["run_all"]:
                skip_report = {"status": "skipped_no_impacted_specs", "pr_diff_filter": diff_res}
                write_ci_reports(skip_report, report_md=args.report_md, report_junit=args.report_junit, report_sarif=args.report_sarif)
                print(json.dumps(skip_report, indent=2))
                sys.exit(0)
    validated_storage_state: Optional[Path] = None
    if args.storage_state:
        try:
            validated_storage_state = validate_storage_state_file(args.storage_state)
        except ValueError as ss_err:
            print(json.dumps({"error": "INVALID_STORAGE_STATE", "message": str(ss_err)}), file=sys.stderr)
            sys.exit(2)
    parsed_extra_headers: Optional[dict[str, str]] = None
    if args.extra_http_headers is not None:
        try:
            parsed_extra_headers = parse_extra_http_headers(args.extra_http_headers)
        except ValueError as hdr_err:
            print(json.dumps({"error": "INVALID_EXTRA_HTTP_HEADERS", "message": str(hdr_err)}), file=sys.stderr)
            sys.exit(2)
    use_auth = True if (args.use_auth or validated_storage_state is not None) else (not args.no_auth)
    workflow = args.workflow
    diff_obligations = []
    if args.pr_diff:
        from utils.pr_diff_catcher import infer_catching_workflow, infer_diff_catching_obligations
        diff_text = Path(args.pr_diff).read_text(encoding="utf-8", errors="replace")
        workflow = infer_catching_workflow(diff_text)
        diff_obligations = infer_diff_catching_obligations(diff_text)
    suites = args.suites
    if suites is None and workflow:
        suites = ["core"]
    orchestrator = PipelineOrchestratorV5(
        prd_path=args.prd,
        base_url=args.url,
        concurrency=args.concurrency,
        use_auth=use_auth,
        headless=not args.headed,
        force_codegen=args.force_codegen,
        required_suites=suites,
        run_id=args.run_id,
        workflow=workflow,
        diff_obligations=diff_obligations,
        verify_ablation=args.verify_ablation,
        storage_state_path=validated_storage_state,
        run_id_prefix=args.run_id_prefix,
        setup_cmd=args.setup_cmd,
        teardown_cmd=args.teardown_cmd,
        reset_state_cmd=args.reset_state_cmd,
        seed_cmd=args.seed_cmd,
        seed_timeout=args.seed_timeout,
        ablation_mode=args.ablation_mode,
        max_mutations=args.max_mutations,
        ablation_workers=args.ablation_workers,
        serialize_hooks=args.serialize_hooks,
        pr_diff_base=args.pr_diff_base,
        pr_diff_files=pr_diff_files_list,
        flaky_retries=args.flaky_retries,
        quarantine_file=args.quarantine_file,
        report_md=args.report_md,
        report_junit=args.report_junit,
        report_sarif=args.report_sarif,
        max_wall_seconds=args.max_wall_seconds,
        max_llm_tokens=args.max_llm_tokens,
        min_mutation_score=args.min_mutation_score,
        extra_http_headers=parsed_extra_headers,
        fail_on_app_bugs=args.fail_on_app_bugs,
    )
    exit_code = asyncio.run(orchestrator.run())
    sys.exit(exit_code)
if __name__ == "__main__":
    main()
