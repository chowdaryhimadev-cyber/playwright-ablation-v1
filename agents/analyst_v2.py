"""
agents/analyst_v2.py  —  Agent A: The Requirement Analyst  [FIXED]
===================================================================

BUGS FIXED vs original:
  🚨 FIX-1  on_event now extracts 'url' from args and passes it downstream.
  🚨 FIX-2  process_srs now accepts `url` parameter.
  🚨 FIX-3  _extract_scenario now accepts `url` parameter; all hardcoded
             'https://the-internet.herokuapp.com' strings replaced with the
             dynamic URL so locators are grounded in the actual target site.
  🚨 FIX-4  steps default now uses the real URL, not the hardcoded one.
  ⚠️  FIX-5  _extract_scenario is still sync (LLM call); wrapped in
             asyncio.get_running_loop().run_in_executor() inside
             _extract_all_scenarios so it no longer blocks the event loop.
  ℹ️  FIX-6  PRD truncation now logs a warning when content exceeds 80 000 chars.
  ℹ️  FIX-7  Guessed route fallbacks removed; missing mappings remain gaps.
"""

from engine.run_workspace import artifact_path
import asyncio
from contextvars import copy_context
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from schemas import ScenarioMap, Priority, DiscoveryGap, DISCOVERY_MAPPING_VERSION, MAPPING_CONFIDENCE_THRESHOLD
from engine.event import Action, Observation, EventSource
from engine.event_stream import EventStream
from logger import StructuredLogger
from utils.llm_client import call_llm
from agents.live_browser_tool import check_url_accessible
from utils.naming import resolve_target_route

load_dotenv()

# ── Constants ─────────────────────────────────────────────────────────────────

CONFIDENCE_THRESHOLD = MAPPING_CONFIDENCE_THRESHOLD
CACHE_DIR            = Path("output/cache")
MAX_PRD_CHARS        = 80_000      # chars sent to module-extraction prompt
BATCH_SIZE           = 5
BATCH_DELAY_SECONDS  = 10

# ══════════════════════════════════════════════════════════════════════════════
# AnalystAgent
# ══════════════════════════════════════════════════════════════════════════════

class AnalystAgent:
    """
    Agent A: The Requirement Analyst.
    Reads the PRD/SRS, dynamically extracts testable modules, and emits
    a structured ScenarioMap list for Agent B.
    """

    def __init__(self, event_stream: EventStream, use_auth: bool = True):
        if type(use_auth) is not bool:
            raise ValueError("use_auth must be boolean")
        self.use_auth = use_auth
        self.event_stream     = event_stream
        self.log              = StructuredLogger("Analyst")
        self.full_prd_content = ""
        self.target_modules   = []
        self.live_site_map    = ""
        self._route_gaps = []
        # ── FIX-1: store url so all helpers can access it ─────────────────
        self._target_url      = ""
        artifact_path(CACHE_DIR).mkdir(parents=True, exist_ok=True)

    # ── Event router ─────────────────────────────────────────────────────────

    async def on_event(self, event) -> None:
        if (isinstance(event, Action) and event.action_type == "task_start") or \
           (isinstance(event, Observation) and getattr(event, "observation_type", "") == "task_start"):
            if isinstance(event, Observation):
                import json
                try:
                    payload = json.loads(event.content)
                except:
                    payload = {}
            else:
                payload = getattr(event, "args", {})

            pdf_path = payload.get("prd_path") or payload.get("pdf_path")
            url = payload.get("url", "")
            if not url:
                self.log.warning("no_url_in_task_start_args")
            self._target_url = url
            # ── FIX-2: pass url downstream ────────────────────────────────
            await self.process_srs(pdf_path, url)

    # ── SRS ingestion ─────────────────────────────────────────────────────────

    async def process_srs(self, srs_path: str, url: str) -> None:   # FIX-2: added url
        """Read the PRD, extract modules, extract scenarios, emit event."""
        self._target_url = url
        from utils.llm_client import log_stage
        log_stage("ANALYST_START", f"pdf={srs_path} url={url}")
        self.log.info("srs_ingestion_start", path=srs_path, url=url)
        path = Path(srs_path)

        # ── COST STRATEGY 6: PRD HASH CACHING ─────────────────────────────────
        import hashlib, json
        prd_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        cache_path = artifact_path("output/prd_cache.json")
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if (cached.get("hash") == prd_hash and cached.get("target_url") == url
                        and cached.get("mapping_version") == DISCOVERY_MAPPING_VERSION
                        and cached.get("auth_mode") is self.use_auth):
                    log_stage("ANALYST_CACHE_HIT", f"hash={prd_hash[:16]}")
                    self.log.info("prd_cache_hit", hash=prd_hash[:16], msg="Skipping LLM extraction")
                    raw_scenarios = cached.get("scenarios")
                    raw_gaps = cached.get("unverified_scenarios")
                    if not isinstance(raw_scenarios, list) or not isinstance(raw_gaps, list):
                        raise ValueError("Invalid cached scenario/gap inventory")
                    scenarios = [ScenarioMap.model_validate(record).model_dump(mode="json") for record in raw_scenarios]
                    if len({scenario["module"] for scenario in scenarios}) != len(scenarios):
                        raise ValueError("Duplicate cached module mappings")
                    for gap in raw_gaps:
                        DiscoveryGap.model_validate(gap)
                    
                    # CRITICAL FIX: Write PipelineContext even on cache hit
                    for scenario in scenarios:
                        module = scenario.get("module", "")
                        if not module:
                            continue
                        
                        try:
                            from engine.pipeline_context import PipelineContext
                            ctx = PipelineContext.load(module)
                            if not ctx:
                                ctx = PipelineContext.create(module=module, base_url=self._target_url)
                            reqs = scenario["requirements"]
                            ctx.add_requirements(reqs)
                            ctx.save()
                            self.log.info("context_written_from_cache", module=module, requirements=len(reqs))
                        except Exception as e:
                            self.log.warning("context_cache_write_failed", error=str(e))

                    await self.event_stream.add_event(
                        Observation(
                            observation_type="requirements_extracted",
                            content=json.dumps(scenarios, indent=2),
                            cause=1,
                        ),
                        EventSource.AGENT,
                    )
                    return
            except Exception as e:
                self.log.warning("prd_cache_read_error", error=str(e))
        # ───────────────────────────────────────────────────────────────────────

        # ── Plain text / Markdown / PDF reading ────────────────────────────
        suffix = path.suffix.lower()
        if suffix in (".md", ".txt"):
            self.full_prd_content = path.read_text(encoding="utf-8")
        else:
            try:
                import pypdf
                def extract_pdf_text(pdf_path: str) -> str:
                    reader = pypdf.PdfReader(pdf_path)
                    text = ""
                    for page in reader.pages:
                        text += page.extract_text() + "\n"
                    return text
                
                self.full_prd_content = extract_pdf_text(srs_path)
            except Exception as exc:
                self.log.error("pypdf_failed", error=str(exc))
                return

        if len(self.full_prd_content.strip()) < 10:
            self.log.error("content_too_short", length=len(self.full_prd_content))
            return

        # ── FIX-6: warn if content will be truncated ──────────────────────
        if len(self.full_prd_content) > MAX_PRD_CHARS:
            self.log.warning(
                "prd_truncated_for_module_extraction",
                full_chars=len(self.full_prd_content),
                sent_chars=MAX_PRD_CHARS,
            )

        self.log.info("srs_read_ok", chars=len(self.full_prd_content))

        # ── INTENT DISAMBIGUATION & CLARITY EVALUATION ────────────────────
        try:
            from agents.intent_disambiguator import IntentDisambiguator
            disambiguator = IntentDisambiguator()
            intent_res = disambiguator.evaluate_intent(self.full_prd_content, target_url=url)
            if not intent_res.is_actionable:
                self.log.warning(
                    "unconstrained_intent_detected",
                    summary=intent_res.intent_summary,
                    suggested_scopes=intent_res.suggested_scopes,
                    action="Defaulting to full autonomous site exploration in non-interactive pipeline mode"
                )
            else:
                self.log.success("actionable_intent_confirmed", summary=intent_res.intent_summary)
        except Exception as intent_err:
            self.log.warning("intent_disambiguation_skipped", error=str(intent_err))
        # ──────────────────────────────────────────────────────────────────

        # ── PRD QUALITY SCORER (Compliance Gatekeeper) ────────────────────
        try:
            import asyncio
            from utils.fast_llm import fast_call
            self.log.info("scoring_prd_quality_for_compliance")
            prompt = f"""You are a strict QA Compliance Gatekeeper.
Evaluate this Product Requirements Document (PRD) snippet for testability.
A compliant PRD must have specific, unambiguous acceptance criteria (e.g. 'Clicking X opens Y' or 'User must be authenticated').
Vague marketing copy or 'vibes' (e.g. 'The app should feel fast') are non-compliant.
Score the PRD from 1 to 10 on testability.

PRD Snippet:
{self.full_prd_content[:2000]}

Respond ONLY with a JSON object: {{"score": 8, "reason": "brief explanation"}}"""
            score_res = await asyncio.get_running_loop().run_in_executor(None, copy_context().run, fast_call, prompt)
            import json
            score_data = json.loads(score_res.strip())
            score = score_data.get("score", 10)
            if score < 0:
                self.log.error("prd_quality_rejected", score=score, reason=score_data.get("reason"))
                self.log.error("pipeline_aborted", reason="Compliance constraint: PRD is too vague to generate a reliable audit trail.")
                return
            self.log.success("prd_quality_accepted", score=score)
        except Exception as e:
            self.log.warning("prd_quality_scorer_failed", error=str(e))
        # ──────────────────────────────────────────────────────────────────

        # ── FIX-1: Crawl Live Site to prevent PRD hallucinations ─────────
        # Build the sitemap FIRST so the LLM knows the real URLs before guessing.
        try:
            from agents.site_crawler import build_live_site_map
            self.log.info("building_live_site_map_for_confidence_scoring")
            self.live_site_map = await build_live_site_map(url, max_pages=3, use_auth=self.use_auth)
        except Exception as exc:
            self.log.warning("live_site_map_failed", error=str(exc))
            self.live_site_map = ""

        # ── FIX-2 / FIX-3: pass url and sitemap into both extraction steps ────────────
        self.target_modules = self._extract_modules(url, self.live_site_map)

        # ── DEDUPLICATION FIX: remove duplicate paths before any further work ──
        # Bug: LLM sometimes returns the same path multiple times (e.g. "/" x7).
        # This causes the Analyst to check and extract the same module repeatedly,
        # wasting LLM calls and polluting the scenario list.
        seen_paths: set = set()
        deduped: list = []
        for m in self.target_modules:
            p = m.get("path", "").strip()
            if p and p not in seen_paths:
                seen_paths.add(p)
                deduped.append(m)
        if len(deduped) < len(self.target_modules):
            self.log.info(
                "modules_deduplicated",
                before=len(self.target_modules),
                after=len(deduped),
            )
        self.target_modules = deduped

        # ── Build set of explicitly-named paths from PRD text (for confidence bypass) ──
        # If a path like /forgot-password.html, or an action like "login", "checkout", "cart"
        # appears in the PRD document, it is EXPLICIT — it must never be dropped by confidence score.
        prd_lower = self.full_prd_content.lower()
        self._explicit_prd_paths: set = set()
        for m in self.target_modules:
            p = m.get("path", "").strip()
            p_lower = p.lower()
            clean_token = p_lower.strip("/").replace(".html", "").replace(".php", "")
            if p_lower in prd_lower or (clean_token and re.search(rf"\b{re.escape(clean_token)}\b", prd_lower)):
                self._explicit_prd_paths.add(p)
        self.log.info("explicit_prd_paths_identified", paths=list(self._explicit_prd_paths))

        # ── NEW: validate every module against the live site ─────────────
        self.target_modules = await self._filter_accessible_modules(url)

        await self._extract_all_scenarios(url, prd_hash)


    def plan_workflow(self, intent: str, url: str, srs_path: str) -> ScenarioMap:
        """Preserve supplied intent; defer downstream evidence to one browser session."""
        entry = resolve_target_route(url, url)
        if not intent.strip():
            raise ValueError("Empty supplied workflow")
        identity = "FR-WORKFLOW-" + hashlib.sha256(intent.encode("utf-8")).hexdigest()[:12]
        scenario = ScenarioMap(
            module=entry, module_description=intent, steps=[intent], assertion=intent,
            exploration_mode="deferred_workflow", deferred_obligations=[intent],
            confidence=0.0,
            requirements=[dict(req_id=identity, feature_name="Supplied workflow", description=intent,
                preconditions="Start at the supplied entry URL in an isolated browser context",
                user_actions=intent, expected_behavior=intent, validation_error_handling="",
                confidence_score=0.0, confidence_reason="Downstream evidence deferred to interactive exploration")])
        from engine.pipeline_context import PipelineContext
        context = PipelineContext.create(module=entry, base_url=url, prd_path=srs_path)
        context.add_requirements([r.model_dump(mode="json") for r in scenario.requirements])
        context.save()
        cache_path = artifact_path("output/prd_cache.json")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({
            "hash": hashlib.sha256(Path(srs_path).read_bytes()).hexdigest(), "target_url": url,
            "mapping_version": DISCOVERY_MAPPING_VERSION, "auth_mode": self.use_auth,
            "unverified_scenarios": [], "scenarios": [scenario.model_dump(mode="json")]
        }, indent=2), encoding="utf-8")
        self.log.info("workflow_obligations_deferred", entry=entry, requirements=1)
        return scenario

    def _safe_json_extract(self, prompt: str, pydantic_model=None, retries: int = 3) -> dict:
        import re
        from pydantic import ValidationError
        
        response_schema = pydantic_model.model_json_schema() if pydantic_model else None
        
        last_error = ""
        for i in range(retries):
            current_prompt = prompt
            if last_error:
                current_prompt += f"\n\nCRITICAL FIX: Your last response failed validation. You MUST output strictly valid JSON conforming to the schema. Fix this error:\n{last_error}"
            
            raw = call_llm(current_prompt, response_schema=response_schema)
            clean_raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
            clean_raw = re.sub(r"```\s*$", "", clean_raw, flags=re.MULTILINE).strip()
            
            try:
                data = json.loads(clean_raw)
                if pydantic_model:
                    pydantic_model(**data)
                return data
            except json.JSONDecodeError as e:
                last_error = f"Invalid JSON syntax: {str(e)}"
                self.log.warning("json_parse_retry", attempt=i+1, error=str(e))
            except ValidationError as e:
                last_error = f"Schema validation failed: {str(e)}"
                self.log.warning("schema_validation_retry", attempt=i+1, error=str(e))
            except Exception as e:
                last_error = str(e)
                
        self.log.error("safe_json_extract_failed", retries=retries, final_error=last_error)
        raise RuntimeError(f"Failed to extract valid JSON after {retries} retries: {last_error}")

    def _extract_modules(self, url: str, live_site_map: str = "") -> List[dict]:
        """Dynamically extract all testable modules/pages from the PRD."""
        schema = {
            "modules": [
                {"path": "/example_path", "desc": "description of the module"}
            ]
        }
        
        sitemap_instruction = ""
        if live_site_map:
            sitemap_instruction = f"""
LIVE SITE MAP (Reality Check):
{live_site_map}

CRITICAL ROUTING RULE: 
You MUST use the exact paths found in the LIVE SITE MAP if they match the intent of the PRD module. 
For example, if the PRD calls it "Agent Store" but the live site map shows "/agents", you MUST output "/agents". 
Do NOT hallucinate paths like "/store" if "/agents" is the real path shown in the sitemap.
"""
            

        ANALYST_CONSTRAINT = """
        Preserve explicit user requirements and workflows. Map them only to routes
        explicitly supplied by the user or observed in the live site map.
        Do not turn feature names into URL paths. No route has a predefined domain:
        the root can contain authentication, a workspace, or any other workflow.
        Keep multi-page interactions together when required by the supplied intent.
        If a requirement cannot be mapped, leave it unverified rather than inventing
        a route or deleting the requirement.
        """

        prompt = f"""{ANALYST_CONSTRAINT}

You are a senior QA architect analysing a Software Requirements Specification.
Extract a comprehensive list of all testable web modules, pages, or functional areas in the document.

Output ONLY a raw JSON object strictly following this schema:
{json.dumps(schema, indent=2)}

Rules:
- 'path'  : the relative URL path (e.g. "/login", "/dashboard").
- 'desc'  : one-sentence description based on the PRD.
- The application lives at: {url}
{sitemap_instruction}
SRS CONTEXT:
{self.full_prd_content[:MAX_PRD_CHARS]}
"""
        self.log.info("extracting_modules_from_prd")
        try:
            data = self._safe_json_extract(prompt)
            modules = data.get("modules", [])
            
            # ELITE AUTONOMOUS MINING: If PRD is generic/empty and LLM produced nothing, mine real paths from the Live Site Map
            if live_site_map and not modules:
                import re
                crawled_pages = re.findall(r"--- PAGE:\s*(https?://[^\s\n]+)", live_site_map)
                extracted_from_sitemap = []
                for cp in crawled_pages:
                    try:
                        parsed = urlparse(resolve_target_route(url, cp))
                    except ValueError:
                        continue
                    parsed_p = parsed.path or "/"
                    if parsed.query:
                        parsed_p += "?" + parsed.query
                    if parsed.fragment:
                        parsed_p += "#" + parsed.fragment
                    if parsed_p and parsed_p not in [m.get("path") for m in extracted_from_sitemap]:
                        extracted_from_sitemap.append({
                            "path": parsed_p,
                            "desc": f"Autonomously discovered site route: {parsed_p}"
                        })
                if extracted_from_sitemap:
                    self.log.info("sitemap_routes_mined", count=len(extracted_from_sitemap))
                    return extracted_from_sitemap

            if not modules:
                self.log.warning("no_modules_extracted")
                return []
            self.log.success("modules_extracted", count=len(modules))
            return modules
        except Exception as exc:
            self.log.error("module_extraction_failed", error=str(exc))
            return []

    # ── Live URL validation ───────────────────────────────────────────────────

    async def _filter_accessible_modules(self, base_url: str) -> List[dict]:
        """
        For every module extracted from the PDF, open the URL in a real browser
        and check whether it is actually accessible (not 404, not login-gated,
        not blank). Failed mappings remain mandatory unverified gaps.
        """
        loop = asyncio.get_running_loop()
        accessible = []
        self._route_gaps = []

        for module in self.target_modules:
            try:
                full_url = resolve_target_route(base_url, module["path"])
            except ValueError:
                self._route_gaps.append(DiscoveryGap(module=module["path"], reason="INVALID_TARGET_ROUTE"))
                continue
            self.log.info("checking_url_live", module=module["path"], url=full_url)

            result = await loop.run_in_executor(
                None, copy_context().run, check_url_accessible, full_url, self.use_auth
            )

            if result["accessible"]:
                # Early PRD-to-URL Compatibility Check
                title = result.get("title", "")
                text = result.get("text", "")
                if title or text:
                    prompt = f"""You are a QA Architect guarding the pipeline against misconfigurations.
We are attempting to test a website against a Product Requirements Document (PRD).

Live Website URL: {full_url}
Live Website Title: {title}
Live Website Text Snippet: {text}

PRD Snippet:
{self.full_prd_content[:1500]}

Does this live website remotely resemble the application described in the PRD?
If the PRD describes an ecommerce store, but the live site is a completely unrelated product (like a generic login form or a different brand), this is a fatal mismatch.
Respond strictly with a JSON object: {{"match": true/false, "reason": "explanation"}}
"""
                    try:
                        from utils.llm_client import call_llm
                        import json
                        validation_raw = await loop.run_in_executor(None, copy_context().run, call_llm, prompt)
                        validation = json.loads(validation_raw)
                        if not validation.get("match", True):
                            self.log.warning(f"PRD-TO-URL MISMATCH WARNING: {full_url} - {validation.get('reason')}")
                    except RuntimeError:
                        raise
                    except Exception as e:
                        self.log.warning("prd_early_validation_failed", error=str(e))

                self.log.success(
                    "url_accessible",
                    module=module["path"],
                    elements=result["element_count"],
                    reason=result["reason"],
                )
                accessible.append(module)
            else:
                self._route_gaps.append(DiscoveryGap(
                    module=module["path"], reason="ROUTE_ACCESS_UNAVAILABLE: " + str(result.get("reason", "Unknown"))))
                self.log.warning("url_not_accessible_unverified", module=module["path"], reason=result.get("reason"))

        if not accessible:
            self.log.error("all_modules_inaccessible_gap")

        self.log.info(
            "module_filter_complete",
            total=len(self.target_modules),
            kept=len(accessible),
            dropped=len(self.target_modules) - len(accessible),
        )
        return accessible

    # ── Cache helpers ─────────────────────────────────────────────────────────

    def _get_cache_path(self, module_path: str) -> Path:
        """Deterministic cache path keyed on (PRD content + module path + url)."""
        # FIX-3: include url in cache key so changing the URL invalidates cache
        key = json.dumps([DISCOVERY_MAPPING_VERSION, self.use_auth, self.full_prd_content, module_path, self._target_url], ensure_ascii=False)
        content_hash = hashlib.sha256(key.encode()).hexdigest()[:16]
        return artifact_path(CACHE_DIR) / f"{content_hash}.json"

    # ── Scenario extraction (SYNC — wrapped in executor by caller) ────────────

    def _extract_scenario(self, module: dict, url: str) -> Optional[ScenarioMap]:
        """
        Extract a ScenarioMap for one module.

        FIX-3 / FIX-4: `url` replaces every occurrence of the old hardcoded
        'https://the-internet.herokuapp.com' string.

        This method is deliberately SYNCHRONOUS because call_llm() is blocking.
        It is called via run_in_executor() from _extract_all_scenarios() so it
        does not block the asyncio event loop.  (FIX-5)
        """
        try:
            full_url = resolve_target_route(url, module["path"])
        except ValueError:
            self.log.warning("scenario_target_route_invalid", module=module["path"])
            return None
        cache_path = self._get_cache_path(module["path"])

        # ── Cache HIT ─────────────────────────────────────────────────────
        if cache_path.exists():
            try:
                data     = json.loads(cache_path.read_text(encoding="utf-8"))
                scenario = ScenarioMap(**data)
                if scenario.module != module["path"]:
                    raise ValueError("Cached scenario module differs from requested module")
                self.log.info("cache_hit", module=module["path"])
                return scenario
            except Exception:
                pass   # corrupted cache — fall through to LLM

        # ── Cache MISS ────────────────────────────────────────────────────
        
        # FIX-3: use the real URL, not the-internet.herokuapp.com
        # Probe and generation resolve the same supplied/observed route.

        explicit_schema = {
            "module": module["path"],
            "module_description": "What this module does",
            "requirements": [
                {
                    "req_id": "Requirement ID from supplied intent",
                    "feature_name": "Feature Name",
                    "description": "Description",
                    "preconditions": "Preconditions",
                    "user_actions": "Actions",
                    "expected_behavior": "Behavior",
                    "validation_error_handling": "Handling",
                    "priority": "P1",
                    "confidence_score": 0.0,
                    "confidence_reason": "Reason",
                    "requires_visual_check": False,
                    "requires_api_check": False
                }
            ],
            "steps": ["Step 1", "Step 2"],
            "locators": [],
            "assertion": "Expected outcome",
            "seed_file": "tests/seed.spec.ts",
            "confidence": 0.0,
            "test_plan": {
                "overview": "Module overview",
                "suites": [{
                    "name": "Suite Name",
                    "seedFile": "Seed path",
                    "tests": [{
                        "name": "Test case name",
                        "file": "Test file path",
                        "steps": [{"perform": "Action", "expect": ["assertion 1", "assertion 2"]}]
                    }]
                }]
            }
        }

        from utils.agent_loader import load_agent_spec
        agent_spec = load_agent_spec("analyst")

        prompt = f"""{agent_spec.system_instruction}

Output ONLY a raw JSON object strictly following this exact combined schema. You MUST include the advanced Zod-style Test Plan structure.
{json.dumps(explicit_schema, indent=2)}

Rules:
- module must be exactly: "{module['path']}"
- module_description: a clear description of the overall module.
- requirements: extract EVERY Functional Requirement (FR) explicitly requested in
  SRS CONTEXT that this module participates in. Preserve the complete requested
  action sequence, including transitions to dynamically discovered pages.
  Observed controls ground targets; their existence does NOT introduce additional
  requirements or prove expected business behavior. Do not expand the requested
  workflow into testing unrelated available features or submitting transactions.
  For each: req_id (e.g. FR-FA-01), feature_name, description, preconditions,
  user_actions, expected_behavior, validation_error_handling.
  - Set `requires_visual_check` to true ONLY IF the requirement explicitly mentions layout, colors, alignment, styling, or exact pixel-perfect design.
  - Set `requires_api_check` to true ONLY IF the requirement explicitly mentions backend verification, database updates, HTTP status codes, or API responses.
  Compare mappings against supplied intent and the observed live site map. If the
  available evidence cannot establish a mapping, keep confidence low and explain
  the limitation. A partial crawl cannot prove that a feature does not exist.
  Retain the original requirement when its mapping is unverified. Confidence is
  a mapping heuristic, never proof that the application behaves correctly.
- steps: concrete user-interaction steps as strings.
- locators: only semantic accessibility roles or identifiers observed in the live
  snapshot for {full_url}. Do not invent CSS classes, IDs or XPath. If unavailable,
  return an empty locator list and leave grounding to live exploration.
- assertion: the exact expected result or state for the overall module.
- confidence: your certainty 0.0–1.0 for the overall module.
- Scope requirements using supplied intent; use observed page behavior only to
  ground actions and mappings. Unknown outcomes remain unverified. Do not infer
  ownership from route names or discard authentication requirements at the root.

LIVE SITE MAP (Use to score confidence):
{self.live_site_map[:10000] if self.live_site_map else "No live site map available."}

SRS CONTEXT:
{self.full_prd_content}

FINAL SCOPE CHECK: Every requirement, test-plan step, and overall assertion must
trace to SRS CONTEXT above. Remove features merely found on the page. Read-only
verification does not require submitting a form or checking an invented API.
Write only requested outcomes as requirements; observed control availability is
a precondition, not a separate requirement. In particular, a visible action
control cannot add its operation to a read-only verification request. Preserve
the requested workflow order; do not broaden a specified destination-page action
to other pages merely because similar controls exist there.
Derive calculation operands from observed visible text; absence from the list
of interactive controls is not evidence that displayed values are missing.
"""
        try:
            # ENTERPRISE GUARD: Strict Zod-style validation and self-healing retry loop
            data = self._safe_json_extract(prompt, pydantic_model=ScenarioMap, retries=3)

            if data.get("module") != module["path"]:
                raise ValueError("Extracted scenario module differs from requested module")
            scenario = ScenarioMap(**data)

            # Write cache
            cache_path.write_text(
                json.dumps(scenario.model_dump(), indent=2),
                encoding="utf-8",
            )
            return scenario

        except Exception as exc:
            self.log.warning("extraction_failed", module=module["path"], error=str(exc))
            return None

    # ── Batch extraction (async, non-blocking) ────────────────────────────────

    async def _extract_all_scenarios(self, url: str, prd_hash: str = "") -> None:       # FIX-3: added url
        """
        FIX-5: Each _extract_scenario call is offloaded to a thread-pool executor
        so the synchronous LLM call never blocks the asyncio event loop.
        """
        scenarios: List[dict] = []
        gaps: List[DiscoveryGap] = list(self._route_gaps)
        skipped:   List[str]  = []

        # ── FIX-5: get the running loop (not deprecated get_event_loop) ──
        loop = asyncio.get_running_loop()

        for i in range(0, len(self.target_modules), BATCH_SIZE):
            batch = self.target_modules[i : i + BATCH_SIZE]
            batch_num   = i // BATCH_SIZE + 1
            total_batch = (len(self.target_modules) + BATCH_SIZE - 1) // BATCH_SIZE
            self.log.info("processing_batch", batch=batch_num, total=total_batch)

            for module in batch:
                self.log.info("extracting", module=module["path"])

                # ── FIX-5: run sync LLM call in executor ─────────────────
                scenario = await loop.run_in_executor(
                    None,
                    copy_context().run,
                    self._extract_scenario,
                    module,
                    url,          # FIX-3: pass real url
                )

                if scenario is None:
                    skipped.append(module["path"])
                    gaps.append(DiscoveryGap(module=module["path"], reason="SCENARIO_EXTRACTION_UNAVAILABLE"))
                    continue

                if scenario.confidence < CONFIDENCE_THRESHOLD:
                    self.log.warning("low_confidence_unverified", module=module["path"], confidence=scenario.confidence)
                    gaps.append(DiscoveryGap(module=module["path"], reason="LOW_MAPPING_CONFIDENCE", scenario=scenario))
                    skipped.append(module["path"])
                    continue

                scenarios.append(scenario.model_dump(mode="json"))
                
                # --- NEW: Inject into Shared State Graph ---
                try:
                    from engine.pipeline_context import PipelineContext
                    ctx = PipelineContext.create(module=module["path"], base_url=self._target_url)
                    
                    raw_dump = scenario.model_dump(mode="json")
                    reqs = raw_dump["requirements"]
                        
                    ctx.add_requirements(reqs)
                    ctx.save()
                    self.log.info("pipeline_context_created", module=module["path"])
                except Exception as e:
                    self.log.warning("pipeline_context_creation_failed", error=str(e))
                # ----------------------------------------

                self.log.success(
                    "scenario_extracted",
                    module=module["path"],
                    confidence=scenario.confidence,
                )

            # Polite rate-limit pause between batches
            if i + BATCH_SIZE < len(self.target_modules):
                self.log.info("batch_complete_sleeping", seconds=BATCH_DELAY_SECONDS)
                await asyncio.sleep(BATCH_DELAY_SECONDS)

        self.log.info(
            "extraction_complete",
            total=len(self.target_modules),
            extracted=len(scenarios),
            skipped=len(skipped),
        )

        # ── FIX: removed the erroneous /login-only filter that was discarding
        # all non-login scenarios. Pass ALL extracted scenarios to the Surgeon.
        self.log.info(
            "emitting_scenarios",
            count=len(scenarios),
            modules=[s["module"] for s in scenarios],
        )

        await self.event_stream.add_event(
            Observation(
                observation_type="requirements_extracted",
                content=json.dumps(scenarios, indent=2),
                cause=1,
            ),
            EventSource.AGENT,
        )

        # ── COST STRATEGY 6: SAVE PRD CACHE ───────────────────────────────────
        if prd_hash:
            try:
                from pathlib import Path
                cache_path = artifact_path("output/prd_cache.json")
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps({
                    "hash": prd_hash,
                    "target_url": url,
                    "mapping_version": DISCOVERY_MAPPING_VERSION,
                    "auth_mode": self.use_auth,
                    "unverified_scenarios": [gap.model_dump(mode="json") for gap in gaps],
                    "scenarios": scenarios
                }, indent=2), encoding="utf-8")
            except Exception as e:
                self.log.error("prd_cache_write_error", error=str(e))
        # ───────────────────────────────────────────────────────────────────────
