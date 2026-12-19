# End-to-End QA Automation Compiler with Action-Ablation Test Verification

> **Standalone CI Gate Available:** Looking for a zero-LLM, zero-Python CLI that catches fake-green Playwright tests in 30 seconds on any existing repo? See **[`playwright-ablation-gate`](https://github.com/chowdaryhimadev-cyber/playwright-ablation-gate)** — extracted directly from this compiler's verification core.

Compiles live `@playwright/mcp` browser traces into `ts-morph` AST-validated Page Object Model Playwright suites and verifies assertions via IR-level Action Ablation (`KILLED` vs. `SURVIVED`) with SHA-256-bound execution evidence. Built for deterministic regression verification on accessible staging and public web apps, failing closed on incomplete exploration or vacuous assertions.

## Multi-Agent Orchestration & Pipeline Architecture

```mermaid
flowchart LR
    U["URL + Workflow / PRD"] --> O["Orchestrator v5"]
    O --> A["Analyst (Obligations)"]
    A --> E["FlowExplorerV2 (@playwright/mcp + DOM Probes)"]
    E --> TS["Trace Synthesis (ControlSnapshot + AX Binding)"]
    TS --> IR["Deterministic IR Compiler (TestPlanIR)"]
    IR --> EM["TS Emitter (Page Object + .spec.ts)"]
    EM --> AST["ts-morph AST Gatekeeper"]
    AST --> JA["JudgeAgent"]
    JA --> PW["Playwright Execution (SHA-256 Bound)"]
    PW --> AB["IR Action Ablation (KILLED vs SURVIVED)"]
    AB -->|SURVIVED: Assertion Gap| IR
    AB -->|KILLED| PASS["exit 0 (Verified)"]
    PW -->|Runtime Locator Failure| SH["ZeroTokenHealer / SelfHealingPREngine"]
    O -.-> UI["FastAPI Dashboard UI (dashboard/server.py)"]
```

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

## Verified Results

* **Offline Unit & Compiler Test Suite (`python -m pytest -q`):** `257` passing (`4` latest experimental telemetry/compaction unit tests pending cleanup).
* **Live Verification (`--no-auth --verify-ablation --force-codegen`):**

| Target | Workflow Type | Explorer | Playwright | Ablation | Exit Code |
| :--- | :--- | :--- | :--- | :--- | :---: |
| `https://demo.playwright.dev/todomvc` | Todo CRUD | `observed` (`1` action) | `PASSED` (`1/1`) | `KILLED` (`ir`, `2` ablated) | `0` |
| `https://www.saucedemo.com` | 11-step login + cart + checkout | `observed` (`11` actions) | `PASSED` (`1/1`) | `KILLED` (`ir`, `8` ablated) | `0` |
| `https://ui.shadcn.com/examples/tasks` | Radix + TanStack Table filter | `observed` (`1` action) | `PASSED` (`1/1`) | `KILLED` (`ir`, `1` ablated) | `0` |
| `https://the-internet.herokuapp.com/javascript_alerts` | Native JS `confirm` dialog | `observed` (`2` actions) | `PASSED` (`1/1`) | `KILLED` (`ir`, `1` ablated) | `0` |
| `https://practice.expandtesting.com/register` | Stateful signup (`unique_value`) | `observed` (`4` actions) | `PASSED` (`1/1`) | `KILLED` (`ir`, `4` ablated) | `0` |
| `https://bstackdemo.com` | React e-commerce filter + cart | `observed` (`2` actions) | `UNVERIFIED` | Blocked by 404 `/failed-request` telemetry | `2` |
| `https://react-shopping-cart-67954.firebaseapp.com` | Occluded custom checkboxes | `observed` (`3` actions) | `ERROR` | Fail-closed replay error | `2` |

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

### 4. Run the live pipeline (CLI)

```bash
python main_v5.py \
  --url "https://demo.playwright.dev/todomvc" \
  --workflow "Add a new todo item 'Buy milk', press Enter, and verify 'Buy milk' is displayed in the todo list." \
  --no-auth --verify-ablation --force-codegen
```

### 5. Launch the Real-Time Dashboard UI (Optional)

Launch the FastAPI dashboard (`dashboard/server.py` + `dashboard/index.html`) to trigger runs, stream live console/browser telemetry, and inspect generated Page Objects, AST gate checks, and Action Ablation verdicts at `http://127.0.0.1:8000`:

```bash
python -m uvicorn dashboard.server:app --host 127.0.0.1 --port 8000 --reload
```

## Known Limitations & Scope

* **Fail-Closed Scope:** Built for accessible staging and public web applications. Intentionally does **not** bypass production WAFs, CAPTCHAs, OAuth/OTP walls, or real payment iframes, and refuses to pass runs with background HTTP 404/console errors unless allowlisted.
* **Custom Non-ARIA Widgets:** Relies on the accessibility tree and DOM probes; deeply occluded custom CSS wrappers without ARIA semantics may fail closed on replay (no visual `(x, y)` VLM click fallback yet).
* **Standalone CI Gate (Shipped):** The static `ts-morph` AST gate and Action Ablation verifier have been extracted into [`chowdaryhimadev-cyber/playwright-ablation-gate`](https://github.com/chowdaryhimadev-cyber/playwright-ablation-gate) for zero-LLM CI verification on any existing Playwright suite.
