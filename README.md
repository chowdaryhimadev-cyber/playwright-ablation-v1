# End-to-End QA Automation Compiler with Action-Ablation Test Verification

Compiles live `@playwright/mcp` browser traces into `ts-morph` AST-validated Page Object Model Playwright suites and verifies assertions via Action Ablation (`KILLED` vs. `SURVIVED`) with SHA-256-bound execution evidence. Built for deterministic regression verification on accessible staging and public web apps, failing closed on incomplete exploration or vacuous assertions.

## Pipeline Architecture

```text
Live URL + Workflow Prompt
  -> agents/explorer_v2/        (FlowExplorerV2 via @playwright/mcp)
  -> utils/trace_synthesis.py   (Fail-closed AX state binding & trace compaction)
  -> utils/ir_compiler.py       (Deterministic TestPlanIR compilation)
  -> validators/ts_emitter.ts   (Typed POM + Playwright .spec.ts emission)
  -> validators/ast_validator.js (ts-morph static gate: bans waitForTimeout/networkidle/ungrounded checks)
  -> Playwright Execution       (SHA-256 source-bound execution evidence)
  -> validators/action_ablation.py (Mutation gate: ablates workflow actions, requires KILLED)
  -> utils/assertion_policy.py  (Fail-closed O1 outcome & provenance verdict gate)
```

## Why It Exists

AI-generated E2E tests frequently pass for the wrong reasons—asserting elements that were already visible before any user action ran, or emitting ungrounded locators and flaky sleeps. This pipeline enforces two hard gates before returning `exit 0`:

1. **Action Ablation (`KILLED` vs. `SURVIVED`):** After a generated Playwright test passes normally, `validators/action_ablation.py` strips workflow action calls (preserving initial navigation/auth setup) and re-runs the spec. If the assertions still pass (`SURVIVED`), the test is vacuous and the pipeline fails closed (`UNVERIFIED`, `exit 2`). Only `KILLED` proves the assertions depend on the executed workflow.
2. **Fail-Closed Grounding & Provenance:** Incomplete exploration (`gap`), unbound action targets, AST violations, or uncovered workflow outcomes (`O1`) refuse silent LLM fallback and exit non-zero.

## Verified v1 Results

* **Offline Unit & Compiler Test Suite (`python -m pytest -v`):** `116/116` passing (including `test_zero_benchmark_hardcoding_in_compiler_sources`, AST gate checks, iframe ref binding, `submit=True` Enter emission, heading resolution, and Action Ablation unit tests).
* **Live Verification (`--no-auth --verify-ablation --force-codegen`):**

| Target | Explorer | Playwright | Ablation | Exit Code | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `https://github.com/microsoft/playwright` (Issues filter) | `observed` (`2` actions) | `PASSED` (`1/1`) | `KILLED` (`ablated_count: 4`) | `0` | Clean end-to-end pass |
| `https://httpbin.org/forms/post` (Form POST) | `observed` (`4` actions) | `PASSED` (`1/1`) | `KILLED` (`ablated_count: 4`) | `0` | Text, radio, checkbox, POST verified |
| `https://opensource-demo.orangehrmlive.com/` (Login + PIM) | `observed` (`4` actions) | `PASSED` (`1/1`) | `KILLED` (`ablated_count: 1`) | `0` | Clean end-to-end pass |
| `https://practicesoftwaretesting.com/` (Search + Cart) | `observed` (`4` actions) | `PASSED` (`1/1`) | `KILLED` (`ablated_count: 4`) | `0` | Clean end-to-end pass |
| `https://automationexercise.com/` (Products + Cart) | `observed` (`4` actions) | `PASSED` (`1/1`) | `SURVIVED` (`ablated_count: 4`) | `2` | Fail-closed: caught vacuous readback assertion |
| `https://www.imdb.com/` (Search) | `gap` (`403 Forbidden`) | Not run | Not run | `2` | Fail-closed: anti-bot block detected |
| `https://www.wikipedia.org/` (Article search) | `gap` (`1` action) | Not run | Not run | `2` | Fail-closed: incomplete `gap` trace refused at Surgeon |

## Quickstart

### 1. Install dependencies

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS/Linux:        source .venv/bin/activate

pip install -r requirements.txt
npm install
npx playwright install chromium
```

### 2. Configure environment

```bash
cp .env.example .env
# Populate at least one LLM API key (e.g., OPENROUTER_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY)
```

### 3. Run the offline test suite

```bash
python -m pytest -v
```

### 4. Run the live pipeline

```bash
python main_v5.py \
  --url "https://httpbin.org/forms/post" \
  --workflow "Fill customer name 'Test User', select a pizza size and topping option, submit the form, and verify the submitted form data response is visible." \
  --no-auth --verify-ablation --force-codegen
```

## v1 Scope & v2 Roadmap

* **v1 Scope:** Scoped to accessible staging and public web applications where automated Playwright sessions are permitted. v1 intentionally does **not** bypass production WAFs, CAPTCHAs, or anti-bot walls (e.g., HTTP 403/418), and fails closed when blocked.
* **Known v1 Trade-off:** `utils/ir_compiler.py` uses deterministic post-hoc heuristics over accessibility-tree snapshot diffs to infer assertions from observed traces, which can occasionally mis-rank candidate text nodes on dense pages.
* **v2 Roadmap:**
  1. Replace post-hoc assertion inference in `ir_compiler.py` with live-verified assertion capture during exploration using `@playwright/mcp`'s `browser_verify_*` tools and direct `browser_generate_locator` passthrough.
  2. Detach `validators/ast_validator.js` and `validators/action_ablation.py` into a standalone CI verification gate for Playwright suites generated by any AI coding agent.
