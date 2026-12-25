import * as fs from "node:fs";



import * as path from "node:path";



import { fileURLToPath } from "node:url";



import * as process from "node:process";



import {



  Project,



  QuoteKind,



  Scope,



  ScriptTarget,



  ModuleKind,



  DiagnosticCategory,



  IndentationText,



} from "ts-morph";



export interface FrameSelectorIR {



  title?: string | null;



  name?: string | null;



  url_substring?: string | null;



  selector?: string | null;



  nth_index?: number | null;
  test_id?: string | null;
  test_id_attr?: string | null;
}



export interface ContainerScopeIR {



  role: string;



  match_mode: "exact" | "regex";



  name?: string | null;



  regex_pattern?: string | null;



  regex_flags?: string;



  has_text?: string | null;



  has_text_exact?: boolean;



  nth_index?: number | null;
  test_id?: string | null;
  test_id_attr?: string | null;
}



export interface LocatorChainIR {



  property_name: string;



  frames: FrameSelectorIR[];



  container?: ContainerScopeIR | null;



  role?: string | null;



  match_mode:



    | "exact"



    | "anchored_badge_regex"



    | "regex"



    | "text_exact"



    | "text_substring"



    | "placeholder_exact"



    | "label_exact"



    | "title_exact"



    | "test_id"
    | "form_attr"
    | "none";



  value?: string | null;



  exact?: boolean | null;



  regex_flags?: string;



  has_text?: string | null;



  nth_index?: number | null;
  test_id_attr?: string | null;
  locator_source?: "live_captured" | "offline_fallback";
  visible_only?: boolean;



  is_collection_container?: boolean;



  is_zero_box_wrapper?: boolean;



  collection_item_role?: "listitem" | "row" | "treeitem" | "gridcell" | null;



}



export interface ActionStepIR {



  kind: "click" | "dblclick" | "hover" | "fill" | "press_sequentially" | "press" | "check" | "uncheck" | "select_option" | "set_input_files" | "handle_dialog" | "drag_to" | "navigate_to_dest" | "reload" | "go_back" | "go_forward" | "keyboard_press" | "wait";
  step_index?: number | null;
  files?: string[];
  dialog_action?: "accept" | "dismiss" | null;
  dialog_prompt_text?: string | null;
  destination_property?: string | null;
  action_role?: "business_mutation" | "navigation" | "login_setup" | "scaffolding";
  value_source?: "literal" | "unique_value" | "external_fixture" | "secret_env" | "search_query";
  secret_env_var?: string | null;
  target_region?: string | null;
  ablated?: boolean;
  route_url?: string | null;



  target_property: string;



  input_param_name?: string | null;



  default_test_value?: string | null;



  key_name?: string | null;



  requires_frame_hydration_guard?: boolean;



}



export interface PomMethodIR {



  method_name: string;



  params: string[];



  steps: ActionStepIR[];



}



export interface AssertionIR {



  obligation_id: string;



  provenance: "EXPLICIT_INTENT" | "OBSERVED_OUTCOME" | "STATE_TRANSITION";



  description: string;



  kind:

    | "to_be_visible"

    | "not_to_be_visible"

    | "to_be_hidden"

    | "to_be_checked"

    | "to_have_url"

    | "to_have_text"

    | "not_to_have_text"

    | "to_contain_text"

    | "not_to_contain_text"

    | "to_have_attribute"

    | "to_have_value"

    | "to_have_count_min"

    | "to_have_count_max"

    | "to_contain_dialog_message";

  negated?: boolean;

  target_property?: string | null;

  checkpoint?: {
    step_id: string;
    requirement_id: string;
    expected_state: string;
    target_node_or_container: string;
    assertion_type: string;
    expected_value?: string | null;
    category: "ACTION_ECHO" | "STATE_TRANSITION" | "WORKFLOW_OUTCOME" | "BUSINESS_INVARIANT";
    evidence?: string;
  } | null;



  expected_value?: string | null;



  expected_var_name?: string | null;

  expected_prefix?: string | null;

  expected_suffix?: string | null;

  expected_regex_pattern?: string | null;



  expected_regex_flags?: string;



  min_count?: number | null;

  max_count?: number | null;

  attribute_name?: string | null;



  assert_on_first_collection_item?: boolean;

  timeout_ms?: number | null;

}



export interface SpecCallIR {



  step_type: "goto" | "pom_call" | "assertion";



  url_path?: string | null;



  pom_method?: string | null;



  pom_args?: string[];

  pom_var_args?: (string | null)[];

  assertion?: AssertionIR | null;



}



export interface RuntimeVarIR {
  var_name: string;
  source: "unique_value" | "external_fixture";
  unique_shape?: "username" | "email" | "slug" | "text" | null;
  prefix?: string;
  env_var?: string | null;
  required?: boolean;
  fallback_value?: string | null;
}

export interface TestPlanIR {



  module_name: string;



  pom_class_name: string;



  pom_instance_name: string;



  test_title: string;



  base_url_fallback: string;
  storage_state_path?: string | null;
  extra_http_headers?: Record<string, string>;
  run_id_env?: string;
  setup_boundary_steps?: number;
  runtime_vars?: RuntimeVarIR[];



  locators: LocatorChainIR[];



  methods: PomMethodIR[];



  spec_flow: SpecCallIR[];



}



function getDuplicateRoleKeysFromEnv(): Set<string> {
  const out = new Set<string>();
  const raw = process.env.QA_DUPLICATE_ROLES;
  if (!raw) return out;
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      for (const item of parsed) out.add(String(item).toLowerCase());
    } else if (parsed && typeof parsed === "object") {
      for (const key of Object.keys(parsed)) out.add(String(key).toLowerCase());
    }
  } catch {
    // ignore malformed QA_DUPLICATE_ROLES
  }
  return out;
}

function escapeRegexLiteral(input: string): string {



  return input.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");



}



function toRegexLiteral(pattern: string, flags: string = "i"): string {



  const safe = pattern.replace(/(?<!\\)\//g, "\\/");



  return `/${safe}/${flags}`;



}



function buildAnchoredBadgeRegexLiteral(baseLabel: string): string {



  const escaped = escapeRegexLiteral(baseLabel);



  return `/^${escaped}(?:\\s*[\\(\\[]?\\d[\\d,.]*[kKmM+]?[\\)\\]]?)?$/i`;



}



function buildFrameChainExpr(rootExpr: string, frames: FrameSelectorIR[]): string {



  let expr = rootExpr;



  for (const frame of frames) {



    let selector: string;



    if (frame.selector) {



      selector = frame.selector;



    } else if (frame.title) {



      selector = `iframe[title=${JSON.stringify(frame.title)}]`;



    } else if (frame.name) {



      selector = `iframe[name=${JSON.stringify(frame.name)}]`;



    } else if (frame.url_substring) {



      selector = `iframe[src*=${JSON.stringify(frame.url_substring)}]`;



    } else {



      throw new Error("Invalid FrameSelectorIR without selector");



    }



    expr += `.frameLocator(${JSON.stringify(selector)})`;



    if (typeof frame.nth_index === "number") {



      expr += `.nth(${frame.nth_index})`;



    }



  }



  return expr;



}



function buildContainerExpr(baseExpr: string, container: ContainerScopeIR): string {



  let expr = baseExpr;



  if (container.test_id && container.test_id.trim()) {
    const attr = (container.test_id_attr || "data-testid").trim();
    if (attr === "data-testid") {
      expr += `.getByTestId(${JSON.stringify(container.test_id.trim())})`;
    } else {
      expr += `.locator(${JSON.stringify(`[${attr}="${container.test_id.trim()}"]`)})`;
    }
  } else if (container.match_mode === "regex" && container.regex_pattern) {
    const flags = container.regex_flags || "i";
    expr += `.getByRole(${JSON.stringify(container.role)}, { name: ${toRegexLiteral(container.regex_pattern, flags)} })`;
  } else if (container.name) {
    expr += `.getByRole(${JSON.stringify(container.role)}, { name: ${JSON.stringify(container.name)}, exact: true })`;
  } else {
    expr += `.getByRole(${JSON.stringify(container.role)})`;
  }



  if (container.has_text) {



    if (container.has_text_exact) {



      expr += `.filter({ hasText: /^${escapeRegexLiteral(container.has_text)}$/ })`;



    } else {



      expr += `.filter({ hasText: ${JSON.stringify(container.has_text)} })`;



    }



  }



  if (typeof container.nth_index === "number") {



    expr += `.nth(${container.nth_index})`;



  }



  return expr;



}



function buildLocatorExpression(loc: LocatorChainIR): string {



  // Top-level page root when no frames, or page.frameLocator(...) when inside iframes



  let expr =



    loc.frames.length > 0



      ? buildFrameChainExpr("page", loc.frames)



      : "this.root";



  if (loc.container) {



    expr = buildContainerExpr(expr, loc.container);



  }



  switch (loc.match_mode) {



    case "none": {
      const marker = !loc.container && loc.locator_source === "live_captured" ? " /* [LIVE_VERIFIED_UNLABELED] */" : "";
      expr += `.getByRole(${JSON.stringify(loc.role!)})${marker}`;
      break;
    }



    case "exact":



      expr += loc.exact === false
        ? `.getByRole(${JSON.stringify(loc.role!)}, { name: ${JSON.stringify(loc.value!)} })`
        : `.getByRole(${JSON.stringify(loc.role!)}, { name: ${JSON.stringify(loc.value!)}, exact: true })`;



      break;



    case "anchored_badge_regex":



      expr += `.getByRole(${JSON.stringify(loc.role!)}, { name: ${buildAnchoredBadgeRegexLiteral(loc.value!)} })`;



      break;



    case "regex":
      if (loc.role) {
        expr += `.getByRole(${JSON.stringify(loc.role!)}, { name: ${toRegexLiteral(loc.value!, loc.regex_flags || "i")} })`;
      } else {
        expr += `.getByText(${toRegexLiteral(loc.value!, loc.regex_flags || "i")})`;
      }
      break;



    case "text_exact":



      expr += `.getByText(${JSON.stringify(loc.value!)}, { exact: true })`;



      break;



    case "text_substring":



      expr += `.getByText(${JSON.stringify(loc.value!)})`;



      break;



    case "placeholder_exact":



      expr += loc.exact === false
        ? `.getByPlaceholder(${JSON.stringify(loc.value!)})`
        : `.getByPlaceholder(${JSON.stringify(loc.value!)}, { exact: true })`;



      break;



    case "label_exact":



      expr += loc.exact === false
        ? `.getByLabel(${JSON.stringify(loc.value!)})`
        : `.getByLabel(${JSON.stringify(loc.value!)}, { exact: true })`;



      break;



    case "title_exact":



      expr += loc.exact === false
        ? `.getByTitle(${JSON.stringify(loc.value!)})`
        : `.getByTitle(${JSON.stringify(loc.value!)}, { exact: true })`;



      break;



    case "test_id": {
      const attr = (loc.test_id_attr || "data-testid").trim();
      if (attr === "data-testid") {
        expr += `.getByTestId(${JSON.stringify(loc.value!)})`;
      } else {
        expr += `.locator(${JSON.stringify(`[${attr}="${loc.value!}"]`)})`;
      }
      break;
    }

    case "form_attr":
      expr += `.locator(${JSON.stringify(loc.value!)})`;
      break;



  }



  if (loc.has_text && loc.has_text.trim()) {



    expr += `.filter({ hasText: ${JSON.stringify(loc.has_text.trim())} })`;



  }



  if (loc.visible_only) {



    expr += `.filter({ visible: true })`;



  }



  if (typeof loc.nth_index === "number") {
    expr += `.nth(${loc.nth_index})`;
  } else if (!loc.container && !loc.has_text && loc.role && loc.value) {
    const dupRoles = getDuplicateRoleKeysFromEnv();
    const roleKey = `${String(loc.role).toLowerCase()}::${String(loc.value).toLowerCase()}`;
    if (dupRoles.has(roleKey)) {
      expr += `.nth(0)`;
    }
  }

  return expr;



}



export function emitFromTestPlanIR(



  ir: TestPlanIR,



  pomOutPath: string,



  specOutPath: string



): void {



  const project = new Project({



    manipulationSettings: {



      quoteKind: QuoteKind.Single,



      indentationText: IndentationText.TwoSpaces,



    },



    compilerOptions: {



      target: ScriptTarget.ES2022,



      module: ModuleKind.CommonJS,



      moduleResolution: 2, // Node



      types: ["node", "@playwright/test"],



      strict: true,



      skipLibCheck: true,



      noEmit: true,



    },



  });



  const locatorByProp = new Map<string, LocatorChainIR>(



    ir.locators.map((l) => [l.property_name, l])



  );



  const usesFrames = ir.locators.some((l) => l.frames.length > 0);



  // Ensure parent directories exist



  const pomDir = path.dirname(pomOutPath);



  if (!fs.existsSync(pomDir)) {



    fs.mkdirSync(pomDir, { recursive: true });



  }



  const specDir = path.dirname(specOutPath);



  if (!fs.existsSync(specDir)) {



    fs.mkdirSync(specDir, { recursive: true });



  }



  // 1. Emit Page Object Model (*Page.ts) via AST



  const pomFile = project.createSourceFile(pomOutPath, "", { overwrite: true });



  pomFile.addImportDeclaration({



    moduleSpecifier: "@playwright/test",



    namedImports: [
      "Locator",
      "Page",
      ...(usesFrames ? ["FrameLocator"] : []),
      ...(ir.methods.some((m) => m.steps.some((s) => s.kind === "handle_dialog")) ? ["Dialog"] : []),
    ],



  });



  pomFile.addImportDeclaration({



    moduleSpecifier: "./BasePage",



    namedImports: ["BasePage"],



  });



  const pomClass = pomFile.addClass({



    name: ir.pom_class_name,



    extends: "BasePage",



    isExported: true,



  });



  const usesDialog = ir.methods.some((m) => m.steps.some((s) => s.kind === "handle_dialog"));
  if (usesDialog) {
    pomClass.addProperty({
      name: "dialogMessages",
      scope: Scope.Public,
      isReadonly: true,
      type: "string[]",
      initializer: "[]",
    });
  }

  for (const loc of ir.locators) {



    pomClass.addProperty({



      name: loc.property_name,



      scope: Scope.Public,



      isReadonly: true,



      type: "Locator",



    });



  }



  const ctorLines = ["super(page);"];

  for (const loc of ir.locators) {



    ctorLines.push(`this.${loc.property_name} = ${buildLocatorExpression(loc)};`);



  }



  pomClass.addConstructor({



    parameters: [{ name: "page", type: "Page" }],



    statements: ctorLines,



  });



  // Generic frame-hydration readiness helper (prevents unhydrated SSR form GET submissions)



  if (usesFrames) {



    pomClass.addMethod({



      name: "waitForFrameHydrated",



      scope: Scope.Private,



      isAsync: true,



      parameters: [{ name: "target", type: "Locator" }],



      returnType: "Promise<void>",



      statements: [



        "await target.waitFor({ state: 'visible' });",



        "await target.evaluate(async (el: Element) => {",



        "  const doc = el.ownerDocument;",



        "  const win = doc?.defaultView || window;",



        "  if (doc && doc.readyState !== 'complete') {",



        "    await new Promise<void>((resolve) => {",



        "      doc.addEventListener('readystatechange', () => {",



        "        if (doc.readyState === 'complete') resolve();",



        "      }, { once: true });",



        "    });",



        "  }",



        "  // Wait for 2 animation frames to ensure React 19 hydrateRoot/commit phase has painted",



        "  await new Promise<void>((resolve) => {",



        "    win.requestAnimationFrame(() => {",



        "      win.requestAnimationFrame(() => resolve());",



        "    });",



        "  });",



        "  // Allow microtasks and synthetic event listeners to bind",



        "  await Promise.resolve();",



        "});",



      ],



    });



  }



  for (const method of ir.methods) {



    const bodyLines: string[] = [];



    for (let si = 0; si < method.steps.length; si++) {
      const step = method.steps[si];

      if (step.ablated) {
        bodyLines.push(`// [ABLATED] ${step.kind}(${step.target_property || "page"})`);
        continue;
      }

      if (step.kind === "navigate_to_dest") {
        bodyLines.push(`await this.page.goto(new URL(${JSON.stringify(step.route_url || "/")}, this.page.url()).toString());`);
        continue;
      }

      if (step.kind === "reload") {
        bodyLines.push(`await this.page.reload({ waitUntil: 'domcontentloaded' });`);
        continue;
      }

      if (step.kind === "go_back") {
        bodyLines.push(`await this.page.goBack({ waitUntil: 'domcontentloaded' });`);
        continue;
      }

      if (step.kind === "go_forward") {
        bodyLines.push(`await this.page.goForward({ waitUntil: 'domcontentloaded' });`);
        continue;
      }

      if (step.kind === "keyboard_press") {
        bodyLines.push(`await this.page.keyboard.press(${JSON.stringify(step.key_name || step.default_test_value || "Enter")});`);
        continue;
      }

      if (step.kind === "wait") {
        bodyLines.push(`await this.page.waitForLoadState('domcontentloaded');`);
        continue;
      }

      if (step.kind === "handle_dialog") {
        // Group contiguous handle_dialog steps so chained dialogs (e.g. confirm -> alert) attach sequentially
        const dlgSteps: ActionStepIR[] = [step];
        while (si + 1 < method.steps.length && method.steps[si + 1].kind === "handle_dialog") {
          si += 1;
          dlgSteps.push(method.steps[si]);
        }
        const buildDialogChain = (idx: number): string => {
          const ds = dlgSteps[idx];
          const varName = idx === 0 ? "dialog" : `dialog${idx + 1}`;
          const promptArg = ds.dialog_prompt_text ? JSON.stringify(ds.dialog_prompt_text) : "";
          const actCall = ds.dialog_action === "dismiss"
            ? `this.dialogMessages.push(${varName}.message()); await ${varName}.dismiss();`
            : `this.dialogMessages.push(${varName}.message()); await ${varName}.accept(${promptArg});`;
          if (idx + 1 < dlgSteps.length) {
            const nextHook = buildDialogChain(idx + 1);
            return `this.page.once('dialog', async (${varName}: Dialog) => { ${nextHook} ${actCall} });`;
          }
          return `this.page.once('dialog', async (${varName}: Dialog) => { ${actCall} });`;
        };
        bodyLines.push(buildDialogChain(0));
        continue;
      }

      const targetExpr = (step.target_property === "root" || !step.target_property) ? "this.root" : `this.${step.target_property}`;



      if (step.requires_frame_hydration_guard && usesFrames) {



        bodyLines.push(`await this.waitForFrameHydrated(${targetExpr});`);



      }switch (step.kind) {
        case "click":
          bodyLines.push(`await ${targetExpr}.click();`);
          break;
        case "dblclick":
          bodyLines.push(`await ${targetExpr}.dblclick();`);
          break;
        case "hover":
          bodyLines.push(`await ${targetExpr}.hover();`);
          break;
        case "fill": {
          const rawVal = step.default_test_value ?? "";
          const envMatch = typeof rawVal === "string" ? rawVal.match(/^\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}$/) : null;
          const secretEnv = step.value_source === "secret_env" && step.secret_env_var ? step.secret_env_var : null;
          const isPasswordTarget = /(?:password|passwd|passcode|pwd)/i.test(step.target_property || "");
          const pwEnvVar = step.action_role === "login_setup" ? "TEST_PASSWORD" : "TEST_INVALID_PASSWORD";
          const formattedLit = secretEnv
            ? `process.env.${secretEnv} || ""`
            : envMatch
              ? `process.env.${envMatch[1]} || ""`
              : isPasswordTarget && typeof rawVal === "string" && rawVal.length > 0
                ? `process.env.${pwEnvVar} || ${JSON.stringify(rawVal)}`
                : (typeof rawVal === "string" && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(rawVal)
                  ? `process.env.TEST_EMAIL || ${JSON.stringify(rawVal)}`
                  : JSON.stringify(rawVal));
          const argExpr = step.input_param_name ? step.input_param_name : formattedLit;
          const searchTag = step.value_source === "search_query" && !step.secret_env_var && step.action_role !== "login_setup"
            ? "/* [VALUE_SOURCE: search_query] */ "
            : "";
          bodyLines.push(`${searchTag}await ${targetExpr}.fill(${argExpr});`);
          break;
        }
        case "press_sequentially": {
          const rawVal = step.default_test_value ?? "";
          const envMatch = typeof rawVal === "string" ? rawVal.match(/^\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}$/) : null;
          const secretEnv = step.value_source === "secret_env" && step.secret_env_var ? step.secret_env_var : null;
          const isPasswordTarget = /(?:password|passwd|passcode|pwd)/i.test(step.target_property || "");
          const pwEnvVar = step.action_role === "login_setup" ? "TEST_PASSWORD" : "TEST_INVALID_PASSWORD";
          const formattedLit = secretEnv
            ? `process.env.${secretEnv} || ""`
            : envMatch
              ? `process.env.${envMatch[1]} || ""`
              : isPasswordTarget && typeof rawVal === "string" && rawVal.length > 0
                ? `process.env.${pwEnvVar} || ${JSON.stringify(rawVal)}`
                : (typeof rawVal === "string" && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(rawVal)
                  ? `process.env.TEST_EMAIL || ${JSON.stringify(rawVal)}`
                  : JSON.stringify(rawVal));
          const argExpr = step.input_param_name ? step.input_param_name : formattedLit;
          const searchTag = step.value_source === "search_query" && !step.secret_env_var && step.action_role !== "login_setup"
            ? "/* [VALUE_SOURCE: search_query] */ "
            : "";
          bodyLines.push(`${searchTag}await ${targetExpr}.pressSequentially(${argExpr});`);
          break;
        }
        case "press":
          bodyLines.push(`await ${targetExpr}.press(${JSON.stringify(step.key_name || "Enter")});`);
          break;
        case "check":
          bodyLines.push(`await ${targetExpr}.check();`);
          break;
        case "uncheck":
          bodyLines.push(`await ${targetExpr}.uncheck();`);
          break;
        case "select_option": {
          const valExpr = step.input_param_name
            ? step.input_param_name
            : JSON.stringify(step.default_test_value ?? "");
          bodyLines.push(`await ${targetExpr}.selectOption(${valExpr});`);
          break;
        }
        case "set_input_files": {
          const filesArr = (step.files && step.files.length > 0)
            ? JSON.stringify(step.files)
            : JSON.stringify(step.default_test_value ? [step.default_test_value] : []);
          bodyLines.push(`await ${targetExpr}.setInputFiles(${filesArr});`);
          break;
        }
        case "drag_to": {
          const destExpr = step.destination_property ? `this.${step.destination_property}` : "this.root";
          bodyLines.push(`await ${targetExpr}.dragTo(${destExpr});`);
          break;
        }
        default:
          throw new Error(`Unmapped ActionStepIR kind: ${(step as any).kind}`);
      }



    }



    pomClass.addMethod({



      name: method.method_name,



      scope: Scope.Public,



      isAsync: true,



      parameters: method.params.map((p) => ({ name: p, type: "string" })),



      returnType: "Promise<void>",



      statements: bodyLines,



    });



  }



  // 2. Emit Playwright Spec (*.spec.ts) via AST



  const specFile = project.createSourceFile(specOutPath, "", { overwrite: true });



  specFile.addImportDeclaration({



    moduleSpecifier: "@playwright/test",



    namedImports: ["test", "expect"],



  });



  const pomStem = path.basename(pomOutPath, ".ts");



  const relPath = path



    .relative(path.dirname(specOutPath), pomOutPath)



    .replace(/\.ts$/, "")



    .replace(/\\/g, "/");



  const relativePomImport = relPath.includes("pages")



    ? (relPath.startsWith(".") ? relPath : `./${relPath}`)



    : `../pages/${pomStem}`;



  specFile.addImportDeclaration({
    moduleSpecifier: relativePomImport,
    namedImports: [ir.pom_class_name],
  });

  if (ir.storage_state_path) {
    specFile.addStatements(
      `test.use({ storageState: process.env.PLAYWRIGHT_STORAGE_STATE || ${JSON.stringify(ir.storage_state_path)} });`
    );
  }

  const specLines: string[] = [
    `const ${ir.pom_instance_name} = new ${ir.pom_class_name}(page);`,
  ];

  const runtimeVars = ir.runtime_vars || [];
  const runIdEnv = (ir.run_id_env || "ABLATION_RUN_ID").replace(/[^A-Za-z0-9_]/g, "") || "ABLATION_RUN_ID";
  if (runtimeVars.some((rv) => rv.source === "unique_value")) {
    specLines.push(`const runId = process.env.${runIdEnv} || \`\${Date.now().toString(36)}\${Math.random().toString(36).slice(2, 6)}\`;`);
  }
  for (const rv of runtimeVars) {
    if (rv.source === "unique_value") {
      const pref = (rv.prefix || "qa").replace(/[^a-zA-Z0-9_-]/g, "") || "qa";
      const alnumPref = (rv.prefix || "qa").toLowerCase().replace(/[^a-z0-9]/g, "") || "qa";
      if (rv.unique_shape === "email") {
        specLines.push(`const ${rv.var_name} = \`${alnumPref}\${runId}@example.test\`;`);
      } else if (rv.unique_shape === "slug") {
        specLines.push(`const ${rv.var_name} = \`${pref}-\${runId}\`;`);
      } else if (rv.unique_shape === "text") {
        specLines.push(`const ${rv.var_name} = \`${pref}_item_\${runId}\`;`);
      } else {
        specLines.push(`const ${rv.var_name} = \`${alnumPref}user\${runId}\`;`);
      }
    } else if (rv.source === "external_fixture" && rv.env_var) {
      if (rv.required !== false) {
        specLines.push(`const ${rv.var_name} = process.env.${rv.env_var};`);
        specLines.push(`if (!${rv.var_name}) { throw new Error("Missing required external fixture env var: ${rv.env_var}"); }`);
      } else {
        specLines.push(`const ${rv.var_name} = process.env.${rv.env_var} || ${JSON.stringify(rv.fallback_value || "")};`);
      }
    }
  }

  const formatExpectedTextExpr = (a: AssertionIR): string => {
    if (a.expected_var_name) {
      if (a.expected_prefix || a.expected_suffix) {
        const escTpl = (s: string) => s.replace(/\\/g, "\\\\").replace(/`/g, "\\`").replace(/\$\{/g, "\\${");
        const pref = a.expected_prefix ? escTpl(a.expected_prefix) : "";
        const suff = a.expected_suffix ? escTpl(a.expected_suffix) : "";
        return `\`${pref}\${${a.expected_var_name}}${suff}\``;
      }
      return a.expected_var_name;
    }
    if (a.expected_regex_pattern && a.expected_regex_pattern.trim()) {
      return toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i");
    }
    const val = a.expected_value || "";
    if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(val)) {
      return `process.env.TEST_EMAIL || ${JSON.stringify(val)}`;
    }
    return JSON.stringify(val);
  };

  for (const call of ir.spec_flow) {



    if (call.step_type === "goto") {

      const rawGoto = (call.url_path || ir.base_url_fallback || "/").trim();
      let relRoute = rawGoto || "/";
      if (/^https?:\/\//i.test(rawGoto)) {
        try {
          const parsed = new URL(rawGoto);
          relRoute = (parsed.pathname || "/") + (parsed.search || "") + (parsed.hash || "");
        } catch {
          relRoute = "/";
        }
      }

      if (!ir.storage_state_path) {
        specLines.push(`// Pre-run ephemeral clean-state reset (zero cross-run pollution)`);
        specLines.push(`if (!process.env.PLAYWRIGHT_STORAGE_STATE && !process.env.AUTH_STATE_PATH) {`);
        specLines.push(`  await page.addInitScript(() => { try { window.localStorage.clear(); window.sessionStorage.clear(); } catch (_) {} });`);
        specLines.push(`  await page.context().clearCookies();`);
        specLines.push(`}`);
      }

      specLines.push(`await page.goto(${JSON.stringify(relRoute)});`);

    } else if (call.step_type === "pom_call" && call.pom_method) {

      const varArgs = call.pom_var_args || [];
      const litArgs = call.pom_args || [];
      const argCount = Math.max(varArgs.length, litArgs.length);
      const renderedArgs: string[] = [];
      for (let ai = 0; ai < argCount; ai++) {
        const vn = varArgs[ai];
        if (typeof vn === "string" && vn.length > 0) {
          renderedArgs.push(vn);
        } else {
          const a = litArgs[ai] ?? "";
          if (typeof a === "string" && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(a)) {
            renderedArgs.push(`process.env.TEST_EMAIL || ${JSON.stringify(a)}`);
          } else {
            renderedArgs.push(JSON.stringify(a));
          }
        }
      }
      const args = renderedArgs.join(", ");

      specLines.push(`await ${ir.pom_instance_name}.${call.pom_method}(${args});`);



    } else if (call.step_type === "assertion" && call.assertion) {



      const a = call.assertion;

      if (a.checkpoint) {
        specLines.push(
          `// [CHECKPOINT: ${a.checkpoint.category} | ${a.checkpoint.step_id} | ${a.checkpoint.requirement_id}] ${a.checkpoint.expected_state}`
        );
      }

      specLines.push(

        `// [PROVENANCE: ${a.provenance}] ${a.obligation_id}: ${a.description}`

      );



      if (a.kind === "to_contain_dialog_message") {
        if (a.expected_regex_pattern) {
          specLines.push(
            `await expect.poll(() => ${ir.pom_instance_name}.dialogMessages.join('\\n')).toMatch(${toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")});`
          );
        } else if (a.expected_value) {
          specLines.push(
            `await expect.poll(() => ${ir.pom_instance_name}.dialogMessages.join('\\n')).toContain(${JSON.stringify(a.expected_value)});`
          );
        } else {
          specLines.push(
            `await expect.poll(() => ${ir.pom_instance_name}.dialogMessages.length).toBeGreaterThan(0);`
          );
        }
        continue;
      }

      if (a.kind === "to_have_url") {



        if (a.expected_regex_pattern) {



          specLines.push(



            `await expect(page).toHaveURL(${toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")});`



          );



        } else {



          specLines.push(



            `await expect(page).toHaveURL(${JSON.stringify(a.expected_value || "")});`



          );



        }



        continue;



      }



      const locMeta = locatorByProp.get(a.target_property!);



      let targetExpr = `${ir.pom_instance_name}.${a.target_property!}`;



      if (a.assert_on_first_collection_item && locMeta?.collection_item_role) {



        targetExpr = `${targetExpr}.getByRole(${JSON.stringify(locMeta.collection_item_role)}).first()`;



      }



      const timeoutOpt = a.timeout_ms && a.timeout_ms > 0 ? `{ timeout: ${Math.round(a.timeout_ms)} }` : "";
      const timeoutArg = timeoutOpt ? `, ${timeoutOpt}` : "";

      switch (a.kind) {

        case "to_be_visible":
          specLines.push(
            a.negated
              ? `await expect(${targetExpr}).not.toBeVisible(${timeoutOpt});`
              : `await expect(${targetExpr}).toBeVisible(${timeoutOpt});`
          );
          break;

        case "not_to_be_visible":
          specLines.push(`await expect(${targetExpr}).not.toBeVisible(${timeoutOpt});`);
          break;

        case "to_be_hidden":
          specLines.push(`await expect(${targetExpr}).toBeHidden(${timeoutOpt});`);
          break;

        case "to_be_checked":
          specLines.push(
            a.negated
              ? `await expect(${targetExpr}).not.toBeChecked(${timeoutOpt});`
              : `await expect(${targetExpr}).toBeChecked(${timeoutOpt});`
          );
          break;

        case "to_have_text": {
          const prefix = a.negated ? "not." : "";
          const hasNonEmptyExpectation = Boolean(
            a.expected_var_name ||
            (a.expected_regex_pattern && a.expected_regex_pattern.trim()) ||
            (a.expected_value && a.expected_value.trim().length > 0)
          );
          if (!a.negated && !hasNonEmptyExpectation) {
            throw new Error(`Refusing to emit empty toHaveText("") assertion on ${targetExpr}`);
          }
          if (a.expected_regex_pattern && !a.expected_var_name) {
            specLines.push(
              `await expect(${targetExpr}).${prefix}toHaveText(${toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")}${timeoutArg});`
            );
          } else {
            specLines.push(
              `await expect(${targetExpr}).${prefix}toHaveText(${formatExpectedTextExpr(a)}${timeoutArg});`
            );
          }
          break;
        }

        case "not_to_have_text":
          if (a.expected_regex_pattern) {
            specLines.push(
              `await expect(${targetExpr}).not.toHaveText(${toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")}${timeoutArg});`
            );
          } else {
            specLines.push(
              `await expect(${targetExpr}).not.toHaveText(${JSON.stringify(a.expected_value || "")}${timeoutArg});`
            );
          }
          break;



        case "to_contain_text": {
          const hasNonEmptyExpectation = Boolean(
            a.expected_var_name ||
            (a.expected_regex_pattern && a.expected_regex_pattern.trim()) ||
            (a.expected_value && a.expected_value.trim().length > 0)
          );
          if (!hasNonEmptyExpectation) {
            throw new Error(`Refusing to emit empty toContainText("") assertion on ${targetExpr}`);
          }
          specLines.push(
            `await expect(${targetExpr}).toContainText(${formatExpectedTextExpr(a)}${timeoutArg});`
          );
          break;
        }

        case "not_to_contain_text": {
          const nctExpected = (a.expected_regex_pattern && !a.expected_var_name)
            ? toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")
            : formatExpectedTextExpr(a);
          specLines.push(
            `await expect(${targetExpr}).not.toContainText(${nctExpected}${timeoutArg});`
          );
          break;
        }

        case "to_have_attribute": {
          const attrExpected = (a.expected_regex_pattern && !a.expected_var_name)
            ? toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "i")
            : formatExpectedTextExpr(a);
          specLines.push(
            `await expect(${targetExpr}).toHaveAttribute(${JSON.stringify(a.attribute_name || "")}, ${attrExpected}${timeoutArg});`
          );
          break;
        }

        case "to_have_value": {
          if (a.expected_regex_pattern && !a.expected_var_name) {
            specLines.push(
              `await expect(${targetExpr}).toHaveValue(${toRegexLiteral(a.expected_regex_pattern, a.expected_regex_flags || "")}${timeoutArg});`
            );
          } else {
            specLines.push(
              `await expect(${targetExpr}).toHaveValue(${formatExpectedTextExpr(a)}${timeoutArg});`
            );
          }
          break;
        }



        case "to_have_count_min":



          specLines.push(



            `expect(await ${targetExpr}.count()).toBeGreaterThanOrEqual(${a.min_count ?? 1});`



          );



          break;

        case "to_have_count_max":
          specLines.push(
            `await expect.poll(async () => await ${targetExpr}.count()).toBeLessThanOrEqual(${a.max_count ?? 0});`
          );
          break;



      }



    }



  }



  specFile.addStatements([



    `test(${JSON.stringify(ir.test_title)}, async ({ page }) => {\n  ${specLines.join("\n  ")}\n});`,



  ]);



  // Verify AST syntax & types before writing files



  const diagnostics = project



    .getPreEmitDiagnostics()



    .filter((d) => d.getCategory() === DiagnosticCategory.Error)



    .filter((d) => {



      const sf = d.getSourceFile();



      return sf === pomFile || sf === specFile;



    })



    // Ignore missing BasePage import or global environment types (node/process/implicit any) when emitting standalone



    .filter((d) => ![2307, 2591, 2304, 7031, 2339].includes(d.getCode()));



  if (diagnostics.length > 0) {



    const messages = diagnostics



      .map((d) => {



        const text = typeof d.getMessageText() === "string" ? d.getMessageText() : JSON.stringify(d.getMessageText());



        return `${d.getCode()}: ${text}`;



      })



      .join("\n");



    throw new Error(`TS_EMITTER_DIAGNOSTIC_ERROR:\n${messages}`);



  }



  pomFile.saveSync();



  specFile.saveSync();



}



// CLI entrypoint: node validators/ts_emitter.js <ir.json> <pomOut.ts> <specOut.ts>



let isMain = false;



try {



  if (typeof import.meta !== "undefined" && import.meta.url) {



    const currentFile = fileURLToPath(import.meta.url);



    isMain = Boolean(



      process.argv[1] &&



      (process.argv[1] === currentFile ||



       process.argv[1].endsWith("ts_emitter.js") ||



       process.argv[1].endsWith("ts_emitter.ts"))



    );



  }



} catch {



  // Ignored in non-ESM



}



if (isMain) {



  const [, , irPath, pomPath, specPath] = process.argv;



  if (!irPath || !pomPath || !specPath) {



    console.error("Usage: ts_emitter <ir.json> <pomOut.ts> <specOut.ts>");



    process.exit(1);



  }



  const raw = JSON.parse(fs.readFileSync(irPath, "utf-8")) as TestPlanIR;



  emitFromTestPlanIR(raw, pomPath, specPath);



}