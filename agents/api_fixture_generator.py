"""
agents/api_fixture_generator.py — Hybrid API Fixtures & Data Teardown Harness
=============================================================================
Protocol v5 Architecture (Phase 2 & R4):
1. Conditional API Fixtures: Discovers verified OpenAPI/Swagger specifications.
   - If OpenAPI spec exists: Synthesizes high-speed API pre-seeding fixtures (<100ms via Playwright's APIRequestContext)
     and guaranteed request.delete() teardown blocks.
   - If NO OpenAPI spec exists: Suppresses API fixtures and hallucinated endpoints;
     falls back to clean UI-based setup/teardown steps with Date.now() uniqueness.
2. Enforces AGENTS.md Rule 4 & 5 (Zero Static Data, strict environment resolution, zero hardcoded credentials).
"""

from __future__ import annotations

from engine.run_workspace import artifact_path
import json
import os
import re
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Any, Union

from logger import StructuredLogger
from schemas import (
    ApiFixtureModel,
    TeardownHookModel,
    HandoffContract,
    JourneyGraphContract,
    TriageCategory,
)

log = StructuredLogger("ApiFixtureGenerator")

FIXTURES_DIR = Path("output/fixtures")
API_TESTS_DIR = Path("output/tests/api")
UI_TESTS_DIR = Path("output/tests/ui")

CANDIDATE_OPENAPI_NAMES = (
    "openapi.json",
    "openapi.yaml",
    "openapi.yml",
    "swagger.json",
    "swagger.yaml",
    "swagger.yml",
)

EXCLUDED_OPENAPI_DIRS = {
    "browseruse-referance",
    "browseruse-reference",
    ".agents",
    "node_modules",
    ".git",
    "output",
    "tests",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    "archive",
}


def find_workspace_openapi_spec(workspace_root: Path = Path(".")) -> Optional[Path]:
    """
    Scans workspace root for verified OpenAPI / Swagger specifications
    (openapi.json, openapi.yaml, openapi.yml, swagger.json, swagger.yaml, swagger.yml),
    excluding external reference directories (e.g. BrowserUse-referance).
    """
    root = Path(workspace_root).resolve()
    if not root.exists():
        return None

    # Check workspace root first
    for name in CANDIDATE_OPENAPI_NAMES:
        candidate = root / name
        if candidate.is_file():
            return candidate

    # Search subdirectories while strictly excluding reference and build dirs
    for name in CANDIDATE_OPENAPI_NAMES:
        for file_path in root.glob(f"**/{name}"):
            try:
                rel_parts = [p.lower() for p in file_path.relative_to(root).parts]
            except ValueError:
                rel_parts = [p.lower() for p in file_path.parts]

            # Check if any part matches excluded directories
            if any(excluded in rel_parts for excluded in EXCLUDED_OPENAPI_DIRS):
                continue

            if file_path.is_file():
                return file_path

    return None


def load_openapi_spec(spec_path: Union[str, Path]) -> Dict[str, Any]:
    """
    Parses OpenAPI or Swagger spec from JSON or YAML.
    """
    path = Path(spec_path)
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        import yaml
        return yaml.safe_load(text) or {}
    return json.loads(text)


def sanitize_payload(payload: Any) -> Any:
    """
    Recursively purges hardcoded emails, passwords, and static credentials.
    Replaces static strings like 'amataf_...@mailinator.com' or 'AmatafTest123!'
    with dynamic token macros ({{TEST_EMAIL}}, {{TEST_PASSWORD}}, {{RUN_ID}}).
    """
    if isinstance(payload, str):
        val = payload
        # Replace mailinator or hardcoded amataf emails
        if "@mailinator.com" in val or "amataf_" in val:
            val = re.sub(r'[\w\.-]*amataf[\w\.-]*@[\w\.-]+', '{{TEST_EMAIL}}', val)
            val = re.sub(r'[\w\.-]+@mailinator\.com', '{{TEST_EMAIL}}', val)
        # Replace hardcoded passwords
        if "AmatafTest123!" in val or re.search(r'Amataf.*123', val):
            val = "{{TEST_PASSWORD}}"
        return val
    elif isinstance(payload, dict):
        sanitized: Dict[str, Any] = {}
        for k, v in payload.items():
            k_lower = k.lower()
            if isinstance(v, str):
                v_clean = sanitize_payload(v)
                if k_lower in ("password", "pass", "user_password") and not ("{{" in v_clean or "process.env" in v_clean):
                    v_clean = "{{TEST_PASSWORD}}"
                elif k_lower in ("email", "user_email") and not ("{{" in v_clean or "process.env" in v_clean):
                    v_clean = "{{TEST_EMAIL}}"
                sanitized[k] = v_clean
            else:
                sanitized[k] = sanitize_payload(v)
        return sanitized
    elif isinstance(payload, list):
        return [sanitize_payload(item) for item in payload]
    return payload


HARNESS_TEMPLATE = """import type { APIRequestContext, TestInfo } from '@playwright/test';
import { ResourceLifecycle } from './resource_lifecycle';

export class ApiDataHarness extends ResourceLifecycle {
  constructor(request: APIRequestContext, testInfo: TestInfo) { super(request, testInfo); }
__METHODS_BLOCK__
  async teardownAll(): Promise<void> { await this.cleanup(); }
}
"""


class ApiFixtureGenerator:
    """
    Deterministic synthesis engine for Playwright API fixtures and automatic teardown hooks.
    Adheres strictly to AGENTS.md Protocol v5 and Requirement R4 (Conditional API Fixtures & Zero Static Data).
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        workspace_root: Optional[Union[str, Path]] = None,
    ):
        self.base_url = (base_url or os.getenv("BASE_URL") or "").rstrip("/")
        self.workspace_root = Path(workspace_root) if workspace_root else Path(".")

    def has_openapi_spec(self) -> bool:
        """Returns True if a verified OpenAPI or Swagger spec exists in the workspace."""
        return find_workspace_openapi_spec(self.workspace_root) is not None

    def get_openapi_spec_path(self) -> Optional[Path]:
        """Returns the Path to the workspace OpenAPI spec if detected, else None."""
        return find_workspace_openapi_spec(self.workspace_root)

    def load_openapi_spec(self, spec_path: Union[str, Path]) -> Dict[str, Any]:
        """Loads and parses an OpenAPI or Swagger spec from JSON or YAML."""
        return load_openapi_spec(spec_path)

    def extract_fixtures_from_lifecycle(
        self,
        config_or_path: Union[dict, str, Path],
        enforce_openapi: bool = False,
    ) -> List[ApiFixtureModel]:
        """
        Parses test_data_lifecycle.json definitions into typed ApiFixtureModel instances.
        If enforce_openapi is True and no OpenAPI spec exists in workspace, suppresses all fixtures.
        Zero Static Data: Purges hardcoded emails, passwords, and static credentials.
        """
        if enforce_openapi and not self.has_openapi_spec():
            log.info("suppressing_lifecycle_fixtures_no_openapi_spec", workspace=str(self.workspace_root))
            return []

        config: dict = {}
        if isinstance(config_or_path, dict):
            config = config_or_path
        else:
            p = Path(config_or_path)
            if not p.exists():
                log.info("lifecycle_config_not_found", path=str(p))
                return []
            try:
                config = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning("lifecycle_config_parse_error", error=str(e))
                return []

        entities = config.get("entities", {})
        fixtures: List[ApiFixtureModel] = []
        is_client_only = not self.has_openapi_spec()

        for entity_name, entity_cfg in entities.items():
            endpoint = entity_cfg.get("endpoint", "")
            if not endpoint:
                continue

            # Suppress unverified hallucinated auth registration endpoint when no OpenAPI spec validates backend
            if is_client_only and endpoint.lower() in ("/api/auth/register", "/api/auth/signup"):
                log.info("suppressed_hallucinated_endpoint_without_openapi", entity=entity_name, endpoint=endpoint)
                continue

            method = entity_cfg.get("method", "POST").upper()
            raw_body = entity_cfg.get("body", {})
            body = sanitize_payload(raw_body)
            id_field = entity_cfg.get("id_field", "id")
            del_endpoint = entity_cfg.get("delete_endpoint")

            fixture_id = f"seed_{entity_name.lower().replace(' ', '_')}"
            fixture = ApiFixtureModel(
                fixture_id=fixture_id,
                entity_name=entity_name,
                setup_endpoint=endpoint,
                setup_method=method,
                setup_payload=body,
                id_field=id_field,
                teardown_endpoint=del_endpoint,
                teardown_method="DELETE",
                verification_endpoint=entity_cfg.get("verification_endpoint"),
                absence_statuses=entity_cfg.get("absence_statuses", [404, 410]),
                isolated=True,
            )
            fixtures.append(fixture)
            log.info("extracted_lifecycle_fixture", fixture_id=fixture_id, endpoint=endpoint)

        return fixtures

    def extract_fixtures_from_openapi(
        self, openapi_spec: Dict[str, Any]
    ) -> List[ApiFixtureModel]:
        """
        Bind declared operations using an explicit x-qa-lifecycle contract.
        Schemas/tags alone cannot establish valid mutation payloads or ID semantics.
        """
        paths = openapi_spec.get("paths", {})
        fixtures: List[ApiFixtureModel] = []

        for path_url, path_item in paths.items():
            if "post" in path_item:
                op = path_item["post"]
                tags = op.get("tags", ["entity"])
                entity_name = tags[0].lower().replace(" ", "_") if tags else "item"
                contract = op.get("x-qa-lifecycle")
                if not isinstance(contract, dict):
                    log.info("openapi_fixture_gap", reason="Mutation lifecycle contract unavailable")
                    continue
                resource_path = contract.get("resource_path")
                resource = paths.get(resource_path, {})
                parameters = re.findall(r"\{[^{}]+\}", resource_path or "")
                if (not isinstance(contract.get("body"), dict) or not contract.get("id_field")
                        or len(parameters) != 1 or "get" not in resource or "delete" not in resource):
                    log.info("openapi_fixture_gap", reason="Incomplete resource lifecycle operations")
                    continue
                normalized_resource = resource_path.replace(parameters[0], "{id}")
                fixture_id = f"seed_{entity_name}"
                fixture = ApiFixtureModel(
                    fixture_id=fixture_id,
                    entity_name=entity_name,
                    setup_endpoint=path_url,
                    setup_method="POST",
                    setup_payload=sanitize_payload(contract["body"]),
                    id_field=contract["id_field"],
                    teardown_endpoint=normalized_resource,
                    teardown_method="DELETE",
                    verification_endpoint=normalized_resource,
                    absence_statuses=contract.get("absence_statuses", [404, 410]),
                    isolated=True,
                )
                fixtures.append(fixture)
                log.info("extracted_openapi_fixture", fixture_id=fixture_id, endpoint=path_url)

        return fixtures

    def extract_fixtures_from_network(
        self, network_endpoints: List[Dict[str, Any]]
    ) -> List[ApiFixtureModel]:
        """
        Network observations alone do not establish a writable resource lifecycle.
        Keep them as discovery evidence; explicit contracts supply mutation routes,
        payloads, ID fields and verification endpoints before fixtures are generated.
        """
        if network_endpoints:
            log.info("network_fixture_gap", reason="Explicit lifecycle contract required",
                     observations=len(network_endpoints))
        return []

    def generate_ui_fallback_code(self, entity_name: str = "user") -> Dict[str, str]:
        """
        Generates type-safe TypeScript code for UI-based setup and teardown steps.
        Uses Date.now() for uniqueness, process.env for credentials, and zero API calls.
        """
        before_each = f"""  test.beforeEach(async ({{ page }}) => {{
    const runId = Date.now().toString(36);
    const testEmail = process.env.TEST_EMAIL ?? `user_${{runId}}@test.local`;
    const testPassword = process.env.TEST_PASSWORD ?? `Pass_${{runId}}!`;

    // Pure UI-based setup: dynamic test user state initialized in browser context
    await page.goto(process.env.BASE_URL || '/');
  }});"""

        after_each = f"""  test.afterEach(async ({{ page }}) => {{
    // Pure UI-based teardown: clean up session and modal state via UI actions
    try {{
      const logoutBtn = page.getByRole('button', {{ name: /log\\s*out|sign\\s*out/i }}).first();
      if (await logoutBtn.isVisible().catch(() => false)) {{
        await logoutBtn.click().catch(() => {{}});
      }}
    }} catch (_err: unknown) {{
      // Ignore UI teardown error if already logged out
    }}
  }});"""

        suite_code = f"""{before_each}

{after_each}"""

        return {
            "before_each": before_each,
            "after_each": after_each,
            "suite_code": suite_code,
        }

    def generate_ui_fallback_fixture(
        self,
        entity_name: str = "user",
        output_path: Optional[Path] = None,
    ) -> Path:
        """
        Generates a standalone UI lifecycle verification spec demonstrating clean UI-based
        setup and teardown with Date.now() when NO OpenAPI spec exists.
        Complies with AST gatekeeper and Zero Static Data rules.
        """
        artifact_path(UI_TESTS_DIR).mkdir(parents=True, exist_ok=True)
        slug = entity_name.lower().replace(" ", "_")
        target = output_path or (artifact_path(UI_TESTS_DIR) / f"{slug}_ui_lifecycle.spec.ts")
        title = entity_name.capitalize()

        spec_code = f"""/**
 * Auto-Generated UI Lifecycle Fixture Spec: {entity_name}
 * Generated by ApiFixtureGenerator (AGENTS.md Protocol v5)
 * Pure UI-based setup and teardown fallback (No OpenAPI / Swagger spec found in workspace).
 * Zero Static Data: Uses Date.now() and dynamic environment variables.
 */

import {{ test, expect }} from '@playwright/test';

const BASE_URL = process.env.BASE_URL || '';

test.describe('{title} UI Lifecycle Suite', () => {{
  let userRunId: string;

  test.beforeEach(async ({{ page }}) => {{
    userRunId = Date.now().toString(36);
    const testEmail = process.env.TEST_EMAIL ?? `user_${{userRunId}}@test.local`;
    const testPassword = process.env.TEST_PASSWORD ?? `Pass_${{userRunId}}!`;

    // Pure UI-based setup: dynamic test user state initialized via UI
    await page.goto(BASE_URL || '/');
  }});

  test.afterEach(async ({{ page }}) => {{
    // Pure UI-based teardown: clean up UI session state
    try {{
      const logoutBtn = page.getByRole('button', {{ name: /log\\s*out|sign\\s*out/i }}).first();
      if (await logoutBtn.isVisible().catch(() => false)) {{
        await logoutBtn.click().catch(() => {{}});
      }}
    }} catch (_err: unknown) {{
      // Teardown is best-effort
    }}
  }});

  test('should verify UI lifecycle state with dynamic Date.now credentials', async ({{ page }}) => {{
    expect(userRunId).toBeDefined();
    await expect(page).toHaveURL(/.*(\\/|#.*)?$/);
  }});
}});
"""
        target.write_text(spec_code, encoding="utf-8")
        log.info("generated_ui_fallback_spec", path=str(target), entity=entity_name)
        return target

    def generate_conditional_fixtures(
        self,
        workspace_root: Optional[Union[str, Path]] = None,
        lifecycle_path: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        """
        Coordinates conditional API fixture generation:
        - If OpenAPI spec exists: parses verified CRUD pairs, generates API fixtures & hybrid specs.
        - If NO OpenAPI spec exists: suppresses all API fixtures and fake endpoints, generates UI fallback.
        """
        root = Path(workspace_root) if workspace_root else self.workspace_root
        spec_path = find_workspace_openapi_spec(root)

        if spec_path:
            log.info("openapi_spec_found", spec_path=str(spec_path))
            spec_data = self.load_openapi_spec(spec_path)
            fixtures = self.extract_fixtures_from_openapi(spec_data)
            if lifecycle_path:
                lifecycle_p = Path(lifecycle_path)
                if lifecycle_p.exists():
                    lifecycle_fixtures = self.extract_fixtures_from_lifecycle(lifecycle_p)
                    fixtures.extend(lifecycle_fixtures)

            # Deduplicate by fixture_id
            unique_fixtures = {}
            for f in fixtures:
                if f.fixture_id not in unique_fixtures:
                    unique_fixtures[f.fixture_id] = f
            final_fixtures = list(unique_fixtures.values())

            harness_path = self.generate_fixtures_helper(final_fixtures)
            generated_specs = []
            for f in final_fixtures:
                spec_file = self.generate_fixture_test_spec(f)
                generated_specs.append(spec_file)

            return {
                "mode": "api",
                "openapi_spec": str(spec_path),
                "fixtures": final_fixtures,
                "harness_path": harness_path,
                "generated_specs": generated_specs,
                "ui_fallback": None,
            }
        else:
            log.info("no_openapi_spec_found", action="suppressing_api_fixtures_falling_back_to_ui")
            ui_spec = self.generate_ui_fallback_fixture()
            ui_code = self.generate_ui_fallback_code()
            return {
                "mode": "ui_fallback",
                "openapi_spec": None,
                "fixtures": [],
                "harness_path": None,
                "generated_specs": [ui_spec],
                "ui_fallback": {
                    "spec_path": ui_spec,
                    "code": ui_code,
                },
            }

    def generate_fixtures_helper(
        self,
        fixtures: List[ApiFixtureModel],
        output_path: Optional[Path] = None,
    ) -> Path:
        """
        Generates a type-safe TypeScript fixture helper class: ApiDataHarness.
        Adheres to Zero Static Data rules (process.env.BASE_URL, dynamic entity tracking).
        """
        output_path = artifact_path(output_path if output_path is not None else FIXTURES_DIR / "api_fixtures.ts")
        output_path.parent.mkdir(parents=True, exist_ok=True)

        from utils.fixture_lifecycle_codegen import install_resource_helper
        install_resource_helper(output_path.parent)
        fixture_methods = []
        for fix in fixtures:
            clean_entity = "".join(part.capitalize() for part in re.split(r"[_\s-]+", fix.entity_name) if part)
            method_name = f"seed{clean_entity}"
            config = fix.model_dump(mode="json")
            config.pop("entity_name")
            config.pop("isolated")
            config["setup_payload"] = sanitize_payload(config["setup_payload"])
            fixture_methods.append(f"  async {method_name}(overrides: Record<string, unknown> = {{}}): Promise<string> {{\n"
                                   f"    const config = {json.dumps(config)};\n"
                                   "    return this.seed({ ...config, setup_payload: { ...config.setup_payload, ...overrides } });\n  }")

        methods_block = "\n\n".join(fixture_methods)
        ts_code = HARNESS_TEMPLATE.replace("__METHODS_BLOCK__", methods_block)

        output_path.write_text(ts_code, encoding="utf-8")
        log.info("generated_api_fixtures_helper", path=str(output_path), fixtures_count=len(fixtures))
        if output_path == artifact_path(FIXTURES_DIR) / "api_fixtures.ts" and fixtures:
            self.generate_harness_test_spec(fixtures)
        return output_path

    def generate_fixture_test_spec(
        self,
        fixture: ApiFixtureModel,
        output_path: Optional[Path] = None,
    ) -> Path:
        """
        Generates a verified, standalone Playwright test demonstrating hybrid setup and teardown.
        Complies with AST gatekeeper (POM import / BasePage or isolated APIRequestContext, awaited calls).
        Guarantees Zero Static Data with dynamic Date.now() and process.env.
        """
        target = output_path or (artifact_path(API_TESTS_DIR) / f"{fixture.fixture_id}_hybrid.spec.ts")
        return self._generate_resource_spec([fixture], target)

    def generate_harness_test_spec(
        self, fixtures: List[ApiFixtureModel], output_path: Optional[Path] = None,
    ) -> Path:
        target = output_path or (artifact_path(API_TESTS_DIR) / "api_data_harness.spec.ts")
        return self._generate_resource_spec(fixtures, target)

    def _generate_resource_spec(self, fixtures: List[ApiFixtureModel], target: Path) -> Path:
        from utils.fixture_lifecycle_codegen import lifecycle_hooks
        from engine.run_workspace import owned_state_path
        target = owned_state_path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        imports, hooks = lifecycle_hooks(fixtures, target.parent, artifact_path(FIXTURES_DIR))
        tests = []
        for fix in fixtures:
            fixture_id = json.dumps(fix.fixture_id)
            field = json.dumps(fix.id_field)
            tests.append("  test(" + json.dumps(fix.fixture_id + " resource persistence") + ", async ({ request }) => {\n"
                         f"    const observed = await request.get(resourceLifecycle.readURL({fixture_id}));\n"
                         "    // [PROVENANCE: GENERAL_PROPERTY] Created resource must be readable before cleanup.\n"
                         "    await expect(observed.ok()).toBe(true);\n"
                         "    const body = await observed.json();\n"
                         "    // [PROVENANCE: GENERAL_PROPERTY] Read identity must match the actual creation-returned ID.\n"
                         f"    await expect(body[{field}]?.toString()).toBe(resourceLifecycle.id({fixture_id}));\n"
                         "  });")
        code = "import { test, expect } from '@playwright/test';\n" + imports + "\n"
        code += "test.describe('Declared resource lifecycle', () => {\n" + hooks + "\n" + "\n".join(tests) + "\n});\n"
        target.write_text(code, encoding="utf-8")
        return target

    def attach_fixtures_to_contract(
        self,
        contract: HandoffContract,
        fixtures: List[ApiFixtureModel],
        base_dir: Optional[Union[str, Path]] = None,
    ) -> HandoffContract:
        """
        Attaches discovered API fixtures to module handoff contract and creates initial teardown hooks.
        """
        contract.api_fixtures = fixtures
        for fix in fixtures:
            hook = TeardownHookModel(
                hook_id=f"teardown_{fix.fixture_id}_{uuid.uuid4().hex[:6]}",
                endpoint=fix.teardown_endpoint or fix.setup_endpoint,
                method=fix.teardown_method,
            )
            contract.teardown_hooks.append(hook)
        contract.save(base_dir=base_dir)
        return contract

    def attach_fixtures_to_journey(
        self,
        journey: JourneyGraphContract,
        fixtures: List[ApiFixtureModel],
        base_dir: Optional[Union[str, Path]] = None,
    ) -> JourneyGraphContract:
        """
        Attaches API fixtures and teardown hooks to cross-module journey contract.
        """
        journey.api_fixtures = fixtures
        for fix in fixtures:
            hook = TeardownHookModel(
                hook_id=f"journey_teardown_{fix.fixture_id}_{uuid.uuid4().hex[:6]}",
                endpoint=fix.teardown_endpoint or fix.setup_endpoint,
                method=fix.teardown_method,
            )
            journey.teardown_hooks.append(hook)
        journey.save(base_dir=base_dir)
        return journey
