/**
 * Hardened AST Gatekeeper (validators/ast_validator.js)
 * Protocol: AGENTS.md Protocol v5 (Deterministic, Zero Static Data)
 * 
 * Usage:
 *   Mode A (Project Scan):  node validators/ast_validator.js
 *   Mode B (Targeted Pair): node validators/ast_validator.js <pom_path> <spec_path>
 */

import { Project, SyntaxKind, DiagnosticCategory, ModuleKind, ModuleResolutionKind } from 'ts-morph';
import fs from 'fs';
import path from 'path';
import { builtinModules } from 'node:module';

// --- Constants & Regex Patterns ---

const FORBIDDEN_SELECTOR_PATTERNS = [
  { name: 'XPath', regex: /^(?:\/|\.\/|xpath=)|\/\/[a-zA-Z]/ },
  { name: 'Raw CSS Class', regex: /(?:^|[\s>+~]|[a-zA-Z0-9_-])\.[a-zA-Z0-9_-]+/ },
  { name: 'Raw CSS ID', regex: /(?:^|[\s>+~])#[a-zA-Z0-9_-]+/ },
  { name: 'Attribute Selector', regex: /\[\s*[\w-]+(?:\s*[\^$*~|]?=\s*['"][^'"]*['"])?\s*\]/ },
  { name: 'Tag Combinator', regex: /\b(?:div|span|button|input|a|p|ul|li|ol|nav|header|footer|form|section|main|table|tr|td|th|select|option)\s*[\s>]\s*(?:div|span|button|input|a|p|ul|li|ol|nav|header|footer|form|section|main|table|tr|td|th|select|option)\b/i },
  { name: 'Brittle Pseudo-Selector', regex: /:(?:has|has-text|nth-child)\(/ }
];

const EPHEMERAL_ID_PATTERNS = [
  /^e_\d+$/,
  /^node_\d+$/,
  /^e\d{1,4}$/,
  /\b(?:aria-)?ref\s*=\s*['"]?e_?\d+['"]?/i,
  /\bdata-ref\s*=\s*['"]?e_?\d+['"]?/i
];

const ASYNC_PLAYWRIGHT_METHODS = new Set([
  // Page actions
  'goto', 'waitForURL', 'addInitScript', 'clearCookies', 'waitForLoadState', 'waitForResponse', 'waitForRequest',
  'waitForNavigation', 'waitForFunction', 'click', 'dblclick', 'fill', 'press',
  'check', 'uncheck', 'selectOption', 'screenshot', 'reload', 'setContent', 'close',
  // Locator actions
  'hover', 'focus', 'blur', 'clear', 'setInputFiles', 'scrollIntoViewIfNeeded', 'tap', 'waitFor',
  // Web-first assertions
  'toBeAttached', 'toBeChecked', 'toBeDisabled', 'toBeEditable', 'toBeEmpty',
  'toBeEnabled', 'toBeFocused', 'toBeHidden', 'toBeInViewport', 'toBeVisible',
  'toContainText', 'toHaveAttribute', 'toHaveClass', 'toHaveCount', 'toHaveCSS',
  'toHaveId', 'toHaveJSProperty', 'toHaveRole', 'toHaveText', 'toHaveValue',
  'toHaveValues', 'toHaveTitle', 'toHaveURL', 'toHaveScreenshot'
]);

const RAW_LOCATOR_METHODS = new Set(['locator', '$', '$$', 'waitForSelector']);
const AMBIGUOUS_SYNC_METHODS = new Set(['clear', 'close', 'delete']);

const HARDCODED_URL_REGEX = /^https?:\/\/[^\s'"`]+$/i;
const HARDCODED_EMAIL_REGEX = /^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$/;
const HARDCODED_PASSWORDS = new Set(['password123', 'admin123', 'secret123', 'testpass']);
const CONTEXT_SENSITIVE_CREDENTIALS = new Set(['secret', 'admin']);

const ALLOWED_PACKAGE_IMPORTS = new Set(['@playwright/test']);

// --- Helper Functions ---

/**
 * Determines if a node is inside a Playwright accessibility/locator query or role option object.
 * E.g., getByRole('button', { name: 'Admin' }), getByText('Admin'), locator({ hasText: 'Admin' }), etc.
 */
function isExemptLocatorQuery(node) {
  let curr = node.getParent();
  while (curr) {
    if (curr.isKind(SyntaxKind.CallExpression)) {
      const expr = curr.getExpression();
      let callName = '';
      if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
        callName = expr.getName();
      } else if (expr.isKind(SyntaxKind.Identifier)) {
        callName = expr.getText();
      }
      if (callName.startsWith('getBy') || RAW_LOCATOR_METHODS.has(callName)) {
        return true;
      }
    }
    if (curr.isKind(SyntaxKind.PropertyAssignment)) {
      const propName = curr.getName();
      if (['name', 'hasText', 'hasNotText', 'exact', 'role'].includes(propName)) {
        return true;
      }
    }
    if (curr.isKind(SyntaxKind.Statement)) {
      break;
    }
    curr = curr.getParent();
  }
  return false;
}

const AUTH_TARGET_KEYWORD_RE = /(?:password|passwd|pwd|username|user|email|login|signin|auth|secret|token)/i;
const SEARCH_QUERY_ANNOTATION = '[VALUE_SOURCE: search_query]';

function hasSearchQueryAnnotation(callNode) {
  const sf = callNode.getSourceFile();
  const fullText = sf.getFullText();
  let cur = callNode;
  while (cur) {
    const leading = fullText.slice(cur.getPos(), cur.getStart());
    if (leading.includes(SEARCH_QUERY_ANNOTATION)) return true;
    const rawText = cur.getText();
    if (rawText.includes(SEARCH_QUERY_ANNOTATION)) return true;
    if (cur.isKind(SyntaxKind.ExpressionStatement) || cur.isKind(SyntaxKind.Statement)) {
      const lineNum = cur.getStartLineNumber();
      if (lineNum > 1) {
        const lines = fullText.split(/\r?\n/);
        const prevLine = lines[lineNum - 2] || '';
        if (prevLine.includes(SEARCH_QUERY_ANNOTATION)) return true;
      }
      break;
    }
    cur = cur.getParent();
  }
  return false;
}

/**
 * Determines if a node is in a sensitive credential context:
 * - Passed to input/fill methods: fill(), type(), pressSequentially(), selectOption()
 *   (unless explicitly annotated as a non-auth `[VALUE_SOURCE: search_query]` on a non-auth locator)
 * - Assigned to a variable or property with sensitive naming: password, pwd, secret, credential, token, auth
 */
function isSensitiveCredentialContext(node) {
  let curr = node.getParent();
  while (curr) {
    // 1. Passed as argument to input/fill methods
    if (curr.isKind(SyntaxKind.CallExpression)) {
      const expr = curr.getExpression();
      let callName = '';
      let targetExprText = '';
      if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
        callName = expr.getName();
        targetExprText = expr.getExpression().getText();
      } else if (expr.isKind(SyntaxKind.Identifier)) {
        callName = expr.getText();
      }
      if (['fill', 'type', 'pressSequentially', 'selectOption'].includes(callName)) {
        const enclosingMethod = curr.getFirstAncestorByKind(SyntaxKind.MethodDeclaration);
        const methodName = enclosingMethod ? enclosingMethod.getName() : '';
        if (
          hasSearchQueryAnnotation(curr) &&
          !AUTH_TARGET_KEYWORD_RE.test(targetExprText) &&
          !AUTH_TARGET_KEYWORD_RE.test(methodName)
        ) {
          return false;
        }
        return true;
      }
    }

    // 2. Assigned to a sensitive variable or constant
    if (curr.isKind(SyntaxKind.VariableDeclaration)) {
      const varName = curr.getName();
      if (/password|pwd|secret|credential|token|auth/i.test(varName)) {
        return true;
      }
    }

    // 3. Property assignment with sensitive key
    if (curr.isKind(SyntaxKind.PropertyAssignment)) {
      const propName = curr.getName();
      if (/password|pwd|secret|credential|token|auth/i.test(propName)) {
        return true;
      }
    }

    // 4. Binary expression assignment: this.password = '...'
    if (curr.isKind(SyntaxKind.BinaryExpression)) {
      const leftText = curr.getLeft().getText();
      if (/password|pwd|secret|credential|token|auth/i.test(leftText)) {
        return true;
      }
    }

    if (curr.isKind(SyntaxKind.Statement)) {
      break;
    }
    curr = curr.getParent();
  }
  return false;
}

/**
 * Determines if an expression node represents a Playwright object (page, locator, context, browser, frame).
 * Distinguishes Playwright .clear(), .close(), .delete() from Set.clear(), Map.clear(), stream.close(), etc.
 */
function isPlaywrightObject(callerNode) {
  if (!callerNode) return false;

  // 1. Check type text if available from ts-morph
  try {
    const type = callerNode.getType();
    const typeText = type.getText();
    if (/\b(?:Set<|Map<|WeakSet<|WeakMap<|Array<|EventEmitter|ReadableStream|WritableStream|Console)\b/.test(typeText)) {
      return false;
    }
    if (/\b(?:Page|Locator|BrowserContext|Browser|Frame|APIRequestContext)\b/.test(typeText)) {
      return true;
    }
  } catch (e) {
    // Fall back to syntactic inspection
  }

  // 2. Syntactic inspection of the caller text
  const text = callerNode.getText();
  const lower = text.toLowerCase();

  // Known Playwright handles
  if (
    lower === 'page' || lower === 'this.page' ||
    lower === 'context' || lower === 'this.context' ||
    lower === 'browser' || lower === 'this.browser' ||
    lower === 'frame' || lower === 'this.frame' ||
    lower === 'root' || lower === 'this.root' ||
    lower === 'request' || lower === 'this.request'
  ) {
    return true;
  }

  // Standard non-Playwright names
  if (
    lower === 'console' ||
    lower === 'window' ||
    lower.includes('set') ||
    lower.includes('map') ||
    lower.includes('cache') ||
    lower.includes('stream') ||
    lower.includes('array') ||
    lower.includes('list')
  ) {
    return false;
  }

  // If caller is a method call returning a locator (e.g. this.getByRole(...), page.locator(...))
  if (callerNode.isKind(SyntaxKind.CallExpression)) {
    const innerCallExpr = callerNode.getExpression();
    let innerMethod = '';
    if (innerCallExpr.isKind(SyntaxKind.PropertyAccessExpression)) {
      innerMethod = innerCallExpr.getName();
    } else if (innerCallExpr.isKind(SyntaxKind.Identifier)) {
      innerMethod = innerCallExpr.getText();
    }
    if (innerMethod.startsWith('getBy') || RAW_LOCATOR_METHODS.has(innerMethod)) {
      return true;
    }
  }

  // If caller is a property access or identifier that indicates a Locator
  if (
    lower.includes('input') ||
    lower.includes('button') ||
    lower.includes('locator') ||
    lower.includes('element') ||
    lower.includes('field') ||
    lower.includes('dropdown') ||
    lower.includes('select') ||
    lower.includes('modal')
  ) {
    return true;
  }

  return false;
}

function getCanonicalPath(filePath, targetDir) {
  const absPath = path.resolve(filePath);
  const normalized = absPath.replace(/\\/g, '/');
  if (normalized.includes(`/output/${targetDir}/`)) {
    return absPath;
  }
  return path.resolve(process.env.QA_WORKSPACE_OUTPUT || 'output', targetDir, path.basename(filePath));
}

function findFilesRecursive(dir, extensionPattern) {
  if (!fs.existsSync(dir)) return [];
  const results = [];
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  for (const entry of entries) {
    const fullPath = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...findFilesRecursive(fullPath, extensionPattern));
    } else if (entry.isFile() && extensionPattern.test(entry.name)) {
      results.push(fullPath);
    }
  }
  return results;
}

function getNodeLocation(node, sourceFile) {
  const start = node.getStart();
  const { line, column } = sourceFile.getLineAndColumnAtPos(start);
  return { line, column };
}

function printViolations(violations, modeName) {
  const byFile = new Map();
  for (const v of violations) {
    if (!byFile.has(v.fileName)) byFile.set(v.fileName, []);
    byFile.get(v.fileName).push(v);
  }

  console.error(`AST_VALIDATION_ERROR: ${violations.length} violation(s) detected across ${byFile.size} file(s) in ${modeName}:\n`);

  for (const [fileName, fileViolations] of byFile.entries()) {
    console.error(`--- ${fileName} (${fileViolations.length} issue${fileViolations.length > 1 ? 's' : ''}) ---`);
    for (const v of fileViolations) {
      console.error(`  [Line ${v.line}:${v.column}] [Rule ${v.ruleId}: ${v.ruleName}]`);
      console.error(`    Error: ${v.message}`);
      console.error(`    Hint:  ${v.hint}`);
    }
    console.error('');
  }
}

// --- Rule Evaluators ---

class AstValidator {
  constructor(project, filesToValidate, isTargetedMode = false, idiomaticMode = false) {
    this.project = project;
    this.filesToValidate = filesToValidate; // Array of SourceFile
    this.isTargetedMode = isTargetedMode;
    this.idiomaticMode = idiomaticMode;
    this.violations = [];
  }

  addViolation(ruleId, ruleName, sourceFile, node, message, hint) {
    const { line, column } = getNodeLocation(node, sourceFile);
    this.violations.push({
      ruleId,
      ruleName,
      filePath: sourceFile.getFilePath(),
      fileName: path.basename(sourceFile.getFilePath()),
      line,
      column,
      message,
      hint
    });
  }

  // Rule 1: TypeScript Compiler Diagnostics Check
  checkRule1_Diagnostics() {
    const diagnostics = this.project.getPreEmitDiagnostics();
    const validatedFilePaths = new Set(this.filesToValidate.map(sf => sf.getFilePath().replace(/\\/g, '/').toLowerCase()));

    for (const d of diagnostics) {
      if (d.getCategory() !== DiagnosticCategory.Error) continue;
      const sf = d.getSourceFile();
      if (!sf) continue;
      const sfPath = sf.getFilePath().replace(/\\/g, '/').toLowerCase();
      if (!validatedFilePaths.has(sfPath)) continue;

      const messageText = typeof d.getMessageText() === 'string'
        ? d.getMessageText()
        : d.getMessageText().getMessageText();

      const start = d.getStart() || 0;
      const { line, column } = sf.getLineAndColumnAtPos(start);

      this.violations.push({
        ruleId: 1,
        ruleName: 'TypeScript Compiler Diagnostics',
        filePath: sf.getFilePath(),
        fileName: path.basename(sf.getFilePath()),
        line,
        column,
        message: `TS${d.getCode()}: ${messageText}`,
        hint: 'Resolve the TypeScript type or syntax error.'
      });
    }
  }

  // Rule 2: Relative Imports Resolution & Export Verification
  checkRule2_RelativeImports() {
    for (const sf of this.filesToValidate) {
      const importDeclarations = sf.getImportDeclarations();
      for (const importDecl of importDeclarations) {
        const specifier = importDecl.getModuleSpecifierValue();
        if (!specifier.startsWith('.')) continue;

        const importingDir = path.dirname(sf.getFilePath());
        const resolvedBase = path.resolve(importingDir, specifier);

        // Check file existence
        const candidateExtensions = ['', '.ts', '.tsx', '.js', '/index.ts', '/index.js'];
        let resolvedFile = null;

        for (const ext of candidateExtensions) {
          const testPath = resolvedBase + ext;
          const testPathNorm = testPath.replace(/\\/g, '/');
          const matchedSf = this.project.getSourceFile(testPath) || this.project.getSourceFile(testPathNorm);
          if (matchedSf) {
            resolvedFile = matchedSf;
            break;
          }
          if (fs.existsSync(testPath) && fs.statSync(testPath).isFile()) {
            resolvedFile = this.project.getSourceFile(testPathNorm) || this.project.addSourceFileAtPath(testPath);
            break;
          }
        }

        if (!resolvedFile) {
          this.addViolation(
            2,
            'Relative Imports Resolution',
            sf,
            importDecl,
            `Cannot resolve relative import '${specifier}'. Target file does not exist.`,
            'Ensure the target file is generated and path matches canonical naming.'
          );
          continue;
        }

        // Verify named exports exist in target file
        const namedImports = importDecl.getNamedImports();
        const exportedDeclarations = resolvedFile.getExportedDeclarations();
        for (const ni of namedImports) {
          const importedName = ni.getName();
          if (!exportedDeclarations.has(importedName)) {
            this.addViolation(
              2,
              'Relative Imports Resolution',
              sf,
              ni,
              `Module '${specifier}' does not export symbol '${importedName}'.`,
              `Verify the class or interface name in '${path.basename(resolvedFile.getFilePath())}' matches '${importedName}'.`
            );
          }
        }
      }
    }  }

  // Rule 3: No Raw CSS Selectors or XPath
  checkRule3_NoRawSelectors() {
    for (const sf of this.filesToValidate) {
      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expression = call.getExpression();
        let methodName = null;

        if (expression.isKind(SyntaxKind.PropertyAccessExpression)) {
          methodName = expression.getName();
        } else if (expression.isKind(SyntaxKind.Identifier)) {
          methodName = expression.getText();
        }

        if (RAW_LOCATOR_METHODS.has(methodName)) {
          const args = call.getArguments();
          if (args.length > 0) {
            const firstArg = args[0];
            let selectorValue = null;

            if (firstArg.isKind(SyntaxKind.StringLiteral) || firstArg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) {
              selectorValue = firstArg.getLiteralText();
            } else if (firstArg.isKind(SyntaxKind.TemplateExpression)) {
              const rawText = firstArg.getText();
              selectorValue = rawText.startsWith('`') && rawText.endsWith('`')
                ? rawText.slice(1, -1)
                : rawText;
            }

            if (selectorValue) {
              // Whitelist :root, explicit test-id attributes, and live-verified single form-control attributes ([name="..."], [aria-label="..."], #id)
              if (
                selectorValue === ':root' ||
                /^\[(?:data-(?:testid|test|cy)|name|aria-label)=["'][^"']+["']\]$/.test(selectorValue) ||
                /^#[A-Za-z][A-Za-z0-9_-]{1,63}$/.test(selectorValue)
              ) {
                continue;
              }

              for (const { name, regex } of FORBIDDEN_SELECTOR_PATTERNS) {
                if (regex.test(selectorValue)) {
                  this.addViolation(
                    3,
                    'No Raw CSS/XPath Selectors',
                    sf,
                    firstArg,
                    `Forbidden ${name} selector '${selectorValue}' detected in call to ${methodName}().`,
                    'Replace raw CSS/XPath with semantic locators: getByRole(), getByText(), getByLabel(), getByPlaceholder(), or getByTestId().'
                  );
                  break;
                }
              }
            }
          }
        }
      }
    }  }

  // Rule 4: No Raw page.locator() in .spec.ts Files
  checkRule4_NoRawSpecLocators() {
    if (this.idiomaticMode) return;
    for (const sf of this.filesToValidate) {
      const filePath = sf.getFilePath().replace(/\\/g, '/');
      const isSpecFile = filePath.endsWith('.spec.ts') || filePath.includes('/tests/');
      if (!isSpecFile) continue;

      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expression = call.getExpression();
        if (expression.isKind(SyntaxKind.PropertyAccessExpression)) {
          const propName = expression.getName();
          const targetText = expression.getExpression().getText();

          if ((targetText === 'page' || targetText === 'this.page') && RAW_LOCATOR_METHODS.has(propName)) {
            this.addViolation(
              4,
              'No Raw Spec Locators',
              sf,
              call,
              `Direct locator call 'page.${propName}()' is forbidden in test spec.`,
              'Test specs must interact via POM methods or scoped component properties.'
            );
          }
        }
      }
    }  }

  // Rule 5: Strict POM Inheritance & this.root Scoping
  checkRule5_StrictPomInheritance() {
    for (const sf of this.filesToValidate) {
      const fileName = path.basename(sf.getFilePath());
      if (fileName === 'BasePage.ts' || fileName === 'BaseComponent.ts') continue;

      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isPomFile = fileName.endsWith('Page.ts') || fileName.endsWith('Component.ts') || filePathNorm.includes('/output/pages/');
      if (!isPomFile) continue;

      const classes = sf.getClasses();
      for (const cls of classes) {
        const className = cls.getName() || 'AnonymousClass';
        const extendsClause = cls.getExtends();

        if (!extendsClause) {
          this.addViolation(
            5,
            'Strict POM Inheritance',
            sf,
            cls,
            `POM class '${className}' must extend 'BasePage' or 'BaseComponent'.`,
            `Add 'export class ${className} extends BasePage' and import BasePage from './BasePage'.`
          );
          continue;
        }

        const baseClassName = extendsClause.getExpression().getText();
        if (baseClassName !== 'BasePage' && baseClassName !== 'BaseComponent') {
          this.addViolation(
            5,
            'Strict POM Inheritance',
            sf,
            extendsClause,
            `POM class '${className}' extends '${baseClassName}', but must extend 'BasePage' or 'BaseComponent'.`,
            'Ensure the class inherits directly from BasePage or BaseComponent.'
          );
        }

        // Verify constructor calls super()
        const constructors = cls.getConstructors();
        if (constructors.length > 0) {
          const ctor = constructors[0];
          const statements = ctor.getStatements();
          let hasSuperCall = false;

          for (const stmt of statements) {
            if (stmt.isKind(SyntaxKind.ExpressionStatement)) {
              const expr = stmt.getExpression();
              if (expr.isKind(SyntaxKind.CallExpression) && expr.getExpression().getKind() === SyntaxKind.SuperKeyword) {
                hasSuperCall = true;
                break;
              }
            }
          }

          if (!hasSuperCall) {
            this.addViolation(
              5,
              'Strict POM Inheritance',
              sf,
              ctor,
              `Constructor in '${className}' must call super().`,
              'Add super(page) for BasePage subclasses or super(page, root) for BaseComponent subclasses.'
            );
          }
        }

        // Verify component scoping uses this.root
        if (baseClassName === 'BaseComponent') {
          const callExpressions = cls.getDescendantsOfKind(SyntaxKind.CallExpression);
          for (const call of callExpressions) {
            const expr = call.getExpression();
            if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
              const callerText = expr.getExpression().getText();
              const methodName = expr.getName();
              if (callerText === 'this.page' && (methodName.startsWith('getBy') || RAW_LOCATOR_METHODS.has(methodName))) {
                this.addViolation(
                  5,
                  'Strict POM Inheritance',
                  sf,
                  call,
                  `Component '${className}' must scope locators to 'this.root', not 'this.page'.`,
                  `Change '${callerText}.${methodName}(...)' to 'this.root.${methodName}(...)'.`
                );
              }
            }
          }
        }
      }
    }  }

  // Rule 6: No Ephemeral Reference IDs
  checkRule6_NoEphemeralIds() {
    for (const sf of this.filesToValidate) {
      const literals = [
        ...sf.getDescendantsOfKind(SyntaxKind.StringLiteral).map(node => ({ node, text: node.getLiteralText() })),
        ...sf.getDescendantsOfKind(SyntaxKind.NoSubstitutionTemplateLiteral).map(node => ({ node, text: node.getLiteralText() })),
        ...sf.getDescendantsOfKind(SyntaxKind.TemplateExpression).map(node => {
          const raw = node.getText();
          const text = raw.startsWith('`') && raw.endsWith('`') ? raw.slice(1, -1) : raw;
          return { node, text };
        })
      ];

      for (const { node, text } of literals) {
        for (const pattern of EPHEMERAL_ID_PATTERNS) {
          if (pattern.test(text)) {
            this.addViolation(
              6,
              'No Ephemeral Reference IDs',
              sf,
              node,
              `Ephemeral perception reference ID '${text}' detected.`,
              'Perception IDs are session-transient. Use semantic locators (role, text, label) instead.'
            );
            break;
          }
        }
      }
    }  }

  // Rule 7: No Unawaited Playwright Promises
  checkRule7_NoUnawaitedPromises() {
    for (const sf of this.filesToValidate) {
      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        let methodName = null;

        if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
          methodName = expr.getName();
        } else if (expr.isKind(SyntaxKind.Identifier)) {
          methodName = expr.getText();
        }

        // Check for forbidden anti-patterns
        if (methodName === 'waitForTimeout') {
          this.addViolation(
            7,
            'No Unawaited Promises / Anti-patterns',
            sf,
            call,
            'page.waitForTimeout() is forbidden.',
            'Replace static timeout with event-driven wait assertions: waitForURL() or expect(locator).toBeVisible().'
          );
          continue;
        }

        if (call.getText().includes('networkidle')) {
          this.addViolation(
            7,
            'No Unawaited Promises / Anti-patterns',
            sf,
            call,
            'The "networkidle" wait strategy is strictly forbidden.',
            'Modern SPAs timeout on networkidle due to WebSockets/polling. Ban networkidle and use "domcontentloaded" plus auto-waiting locator assertions.'
          );
          continue;
        }

        if (methodName === 'evaluate') {
          const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
          if (filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/')) {
            this.addViolation(
              7,
              'No Unawaited Promises / Anti-patterns',
              sf,
              call,
              'page.evaluate() is forbidden in test specs.',
              'Interact strictly via Playwright locators and POM methods.'
            );
            continue;
          }
        }

        const ASYNC_EXPECT_MATCHERS = new Set([
          'toBeVisible', 'toBeHidden', 'toBeEnabled', 'toBeDisabled', 'toBeChecked',
          'toHaveURL', 'toHaveText', 'toContainText', 'toHaveValue', 'toHaveCount',
          'toHaveAttribute', 'toHaveTitle'
        ]);
        const isExpectAssertion = ASYNC_EXPECT_MATCHERS.has(methodName) && /\bexpect(?:\.(?:poll|soft))?\s*\(/.test(call.getText());
        if (ASYNC_PLAYWRIGHT_METHODS.has(methodName) || isExpectAssertion) {
          // For ambiguous method names (clear, close, delete), only flag when called on Playwright objects
          if (!isExpectAssertion && AMBIGUOUS_SYNC_METHODS.has(methodName)) {
            let callerNode = null;
            if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
              callerNode = expr.getExpression();
            }
            if (!callerNode || !isPlaywrightObject(callerNode)) {
              continue;
            }
          }

          // Verify call is awaited or returned
          let isAwaited = false;
          let current = call.getParent();

          while (current) {
            if (current.isKind(SyntaxKind.AwaitExpression)) {
              isAwaited = true;
              break;
            }
            if (current.isKind(SyntaxKind.ReturnStatement)) {
              isAwaited = true;
              break;
            }
            if (current.isKind(SyntaxKind.ArrowFunction)) {
              if (current.getBody() === call) {
                isAwaited = true;
                break;
              }
            }
            if (current.isKind(SyntaxKind.CallExpression)) {
              const outerCaller = current.getExpression().getText();
              if (outerCaller === 'Promise.all' || outerCaller === 'Promise.race' || outerCaller === 'Promise.allSettled') {
                isAwaited = true;
                break;
              }
            }
            if (current.isKind(SyntaxKind.ExpressionStatement)) {
              break;
            }
            current = current.getParent();
          }

          if (!isAwaited) {
            this.addViolation(
              7,
              'No Unawaited Promises',
              sf,
              call,
              `Playwright async operation '${methodName}()' must be awaited.`,
              `Prefix the statement with 'await ${call.getText()}'.`
            );
          }
        }
      }
    }  }

  // Rule 8: Zero Static Data
  checkRule8_ZeroStaticData() {
    for (const sf of this.filesToValidate) {
      const literals = [
        ...sf.getDescendantsOfKind(SyntaxKind.StringLiteral).map(node => ({ node, text: node.getLiteralText() })),
        ...sf.getDescendantsOfKind(SyntaxKind.NoSubstitutionTemplateLiteral).map(node => ({ node, text: node.getLiteralText() })),
        ...sf.getDescendantsOfKind(SyntaxKind.TemplateExpression).map(node => {
          const raw = node.getText();
          const text = raw.startsWith('`') && raw.endsWith('`') ? raw.slice(1, -1) : raw;
          return { node, text };
        })
      ];

      for (const { node, text } of literals) {
        // 1. Hardcoded absolute URLs
        const parent = node.getParent();
        const parentText = parent ? parent.getText() : '';
        const isEnvFallback = parentText.includes('process.env.');

        if (HARDCODED_URL_REGEX.test(text) || (node.isKind(SyntaxKind.TemplateExpression) && /^https?:\/\//i.test(text))) {
          // Allow if it's an explicit fallback for process.env.BASE_URL (e.g. process.env.BASE_URL || 'https://...')
          if (isEnvFallback || parentText.includes('BASE_URL')) {
            continue;
          }

          this.addViolation(
            8,
            'Zero Static Data',
            sf,
            node,
            `Hardcoded URL '${text}' violates the Zero Static Data standard.`,
            'Use process.env.BASE_URL or relative route paths (e.g. /login).'
          );
          continue;
        }

        // 2. Hardcoded test emails
        if (HARDCODED_EMAIL_REGEX.test(text)) {
          const isDynamicTemplateEmail =
            node.isKind(SyntaxKind.TemplateExpression) &&
            node.getTemplateSpans().some(span => {
              const e = span.getExpression();
              return !(
                e.isKind(SyntaxKind.StringLiteral) ||
                e.isKind(SyntaxKind.NoSubstitutionTemplateLiteral) ||
                e.isKind(SyntaxKind.NumericLiteral)
              );
            });
          if (isExemptLocatorQuery(node) || isEnvFallback || parentText.includes('TEST_EMAIL') || isDynamicTemplateEmail) {
            continue;
          }
          this.addViolation(
            8,
            'Zero Static Data',
            sf,
            node,
            `Hardcoded test email '${text}' violates the Zero Static Data standard.`,
            'Derive credentials dynamically using process.env.TEST_EMAIL.'
          );
          continue;
        }

        // 3. Hardcoded passwords / credentials
        const lower = text.toLowerCase();
        if (HARDCODED_PASSWORDS.has(lower)) {
          if (!isExemptLocatorQuery(node) && !isEnvFallback) {
            this.addViolation(
              8,
              'Zero Static Data',
              sf,
              node,
              `Hardcoded credential '${text}' violates the Zero Static Data standard.`,
              'Derive sensitive credentials dynamically using process.env.TEST_PASSWORD.'
            );
          }
        } else if (CONTEXT_SENSITIVE_CREDENTIALS.has(lower)) {
          if (!isExemptLocatorQuery(node) && !isEnvFallback && isSensitiveCredentialContext(node)) {
            this.addViolation(
              8,
              'Zero Static Data',
              sf,
              node,
              `Hardcoded credential '${text}' violates the Zero Static Data standard.`,
              'Derive sensitive credentials dynamically using process.env.TEST_PASSWORD.'
            );
          }
        }
      }

      // Rule 8b: Flag hardcoded numeric counter badges in navigation link/tab/menuitem locators
      const callExprs = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExprs) {
        const expr = call.getExpression();
        const methodName = expr.isKind(SyntaxKind.PropertyAccessExpression) ? expr.getName() : (expr.isKind(SyntaxKind.Identifier) ? expr.getText() : '');
        if (methodName !== 'getByRole') continue;
        const args = call.getArguments();
        if (args.length < 2) continue;
        const roleArg = args[0];
        const roleVal = (roleArg.isKind(SyntaxKind.StringLiteral) || roleArg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) ? roleArg.getLiteralText().toLowerCase() : '';
        if (!['link', 'tab', 'menuitem'].includes(roleVal)) continue;
        const optsArg = args[1];
        if (!optsArg.isKind(SyntaxKind.ObjectLiteralExpression)) continue;
        const nameProp = optsArg.getProperty('name');
        if (!nameProp || !nameProp.isKind(SyntaxKind.PropertyAssignment)) continue;
        const nameInit = nameProp.getInitializer();
        if (!nameInit) continue;
        const nameText = nameInit.getText();
        const hasLiteralBadge = /\(\s*\d[\d,.kKmM]*\s*\)/.test(nameText) && !/\\d/.test(nameText);
        if (hasLiteralBadge) {
          this.addViolation(
            8,
            'Zero Static Data',
            sf,
            call,
            `Hardcoded live counter badge in getByRole('${roleVal}', { name: ${nameText} }) will break when counts change.`,
            `Use an anchored badge regex such as /^Label(?:\\s*\\(\\d[\\d,.kKmM]*\\))?$/i instead of a literal count.`
          );
        }
      }
    }  }

  // Rule 9: Strict Typing (No any Types)
  checkRule9_NoAnyTypes() {
    for (const sf of this.filesToValidate) {
      const anyKeywords = sf.getDescendantsOfKind(SyntaxKind.AnyKeyword);
      for (const node of anyKeywords) {
        this.addViolation(
          9,
          'Strict Typing',
          sf,
          node,
          "Explicit 'any' type is forbidden.",
          "Replace 'any' with a concrete type (Page, Locator, string, etc.) or 'unknown'."
        );
      }
    }  }

  // Rule 10: Zero Proprietary SDK Imports (Ejection Seat / Zero Vendor Lock-In)
  checkRule10_ZeroProprietaryImports() {
    const outputDir = path.resolve(process.env.QA_WORKSPACE_OUTPUT || 'output').replace(/\\/g, '/').toLowerCase();

    for (const sf of this.filesToValidate) {
      const importDeclarations = sf.getImportDeclarations();
      for (const importDecl of importDeclarations) {
        const specifier = importDecl.getModuleSpecifierValue();

        // 1. Check external package imports (non-relative)
        if (!specifier.startsWith('.')) {
          if (!ALLOWED_PACKAGE_IMPORTS.has(specifier)
              && !builtinModules.includes(specifier.replace(/^node:/, ''))) {
            this.addViolation(
              10,
              'Zero Proprietary SDK Imports (Ejection Seat)',
              sf,
              importDecl,
              `Forbidden external or proprietary import '${specifier}' detected. Only Playwright and native Node modules are permitted.`,
              'Remove proprietary vendor SDK imports to guarantee pure, vendor-neutral Playwright TypeScript tests.'
            );
          }
          continue;
        }

        // 2. Check relative imports escaping output root (boundary leakage)
        const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
        if (filePathNorm.includes('/output/')) {
          const importingDir = path.dirname(sf.getFilePath());
          const resolvedPath = path.resolve(importingDir, specifier).replace(/\\/g, '/').toLowerCase();

          if (!resolvedPath.startsWith(outputDir + '/') && resolvedPath !== outputDir) {
            this.addViolation(
              10,
              'Zero Proprietary SDK Imports (Ejection Seat)',
              sf,
              importDecl,
              `Relative import '${specifier}' escapes the generated 'output/' directory.`,
              'All test dependencies must reside within output/ so tests can be ejected and run independently with npx playwright test.'
            );
          }
        }
      }
    }  }

  // Rule 11: Hydration Check Before Interactive Clicks
  checkRule11_HydrationBeforeClicks() {
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      if (!filePathNorm.endsWith('.spec.ts')) continue;

      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        let methodName = '';
        if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
          methodName = expr.getName();
        }
        if (methodName !== 'click') continue;

        const stmt = call.getFirstAncestorByKind(SyntaxKind.ExpressionStatement);
        if (!stmt) continue;

        const parentBlock = stmt.getParent();
        if (!parentBlock || !parentBlock.getChildrenOfKind) continue;

        const statements = parentBlock.getChildrenOfKind(SyntaxKind.ExpressionStatement);
        const stmtIndex = statements.indexOf(stmt);
        if (stmtIndex <= 0) continue;

        const prevText = statements.slice(Math.max(0, stmtIndex - 2), stmtIndex)
          .map(s => s.getText())
          .join('\n');

        const hasHydrationCheck = prevText.includes('toBeEnabled') || 
                                  prevText.includes('toBeVisible') || 
                                  prevText.includes('waitFor') ||
                                  prevText.includes('isVisible') ||
                                  prevText.includes('expect(');

        if (!hasHydrationCheck) {
          this.addViolation(
            11,
            'Hydration Check Before Clicks',
            sf,
            call,
            'Interactive click() must be preceded by a hydration/readiness assertion (toBeEnabled or toBeVisible).',
            'Precede click() with await expect(locator).toBeEnabled() or await expect(locator).toBeVisible() to ensure client-side hydration has completed.'
          );
        }
      }
    }  }

  // Rule 12: No Ambiguous Mutated Roles (Trace-Driven Container Scoping or Disambiguation)
  checkRule12_NoAmbiguousMutatedRoles() {
    let duplicateRoles = new Set();
    try {
      if (process.env.QA_DUPLICATE_ROLES) {
        const parsed = JSON.parse(process.env.QA_DUPLICATE_ROLES);
        if (Array.isArray(parsed)) {
          duplicateRoles = new Set(parsed.map(x => String(x).toLowerCase()));
        } else if (parsed && typeof parsed === 'object') {
          duplicateRoles = new Set(Object.keys(parsed).map(k => k.toLowerCase()));
        }
      }
    } catch (_) {}
    if (duplicateRoles.size === 0) return;

    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isPomFile = filePathNorm.includes('/pages/') || filePathNorm.endsWith('Page.ts') || filePathNorm.endsWith('Component.ts');
      const isSpecFile = filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/');
      if (!isPomFile && !isSpecFile) continue;

      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        let methodName = '';
        if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
          methodName = expr.getName();
        } else if (expr.isKind(SyntaxKind.Identifier)) {
          methodName = expr.getText();
        }

        if (methodName !== 'getByRole') continue;

        const args = call.getArguments();
        if (args.length < 2) continue;

        const roleArg = args[0];
        let roleVal = '';
        if (roleArg.isKind(SyntaxKind.StringLiteral) || roleArg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) {
          roleVal = roleArg.getLiteralText();
        }

        const optsArg = args[1];
        if (!optsArg.isKind(SyntaxKind.ObjectLiteralExpression)) continue;

        const nameProp = optsArg.getProperty('name');
        if (!nameProp || !nameProp.isKind(SyntaxKind.PropertyAssignment)) continue;

        const nameInit = nameProp.getInitializer();
        let nameVal = '';
        if (nameInit.isKind(SyntaxKind.StringLiteral) || nameInit.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) {
          nameVal = nameInit.getLiteralText();
        }
        if (!roleVal || !nameVal || !duplicateRoles.has(`${roleVal.toLowerCase()}:${nameVal.toLowerCase()}`)) continue;

        const stmt = call.getFirstAncestorByKind(SyntaxKind.ExpressionStatement) ||
                     call.getFirstAncestorByKind(SyntaxKind.GetAccessor) ||
                     call.getFirstAncestorByKind(SyntaxKind.VariableDeclaration) ||
                     call.getFirstAncestorByKind(SyntaxKind.PropertyDeclaration);

        const fullChainText = stmt ? stmt.getText() : call.getText();
        const callerExpr = expr.isKind(SyntaxKind.PropertyAccessExpression) ? expr.getExpression().getText() : '';
        const targetCallIdx = fullChainText.lastIndexOf(call.getText());
        const leadingChain = targetCallIdx >= 0 ? fullChainText.slice(0, targetCallIdx) : '';
        const hasContainer = /\.filter\(\s*\{\s*hasText:|\.\s*getByRole\(|\.\s*locator\(/.test(leadingChain) ||
                             /\.filter\(\s*\{\s*hasText:|\.\s*getByRole\(|\.\s*locator\(/.test(callerExpr);
        const hasIndex = /\.nth\(|\.first\(|\.last\(/.test(fullChainText);

        if (!hasContainer && !hasIndex) {
          this.addViolation(
            12,
            'No Ambiguous Mutated Roles',
            sf,
            call,
            `Locator getByRole('${roleVal}', { name: '${nameVal}' }) has >1 observed match and lacks container scoping or index disambiguation (.nth()).`,
            `Scope to a named landmark/container or disambiguate with trace-recorded .nth().`
          );
        }
      }
    }  }

  // Rule 13: No Naked Role Locators (getByRole('link') / getByRole('button') without name)
  checkRule13_NoNakedRoleLocators() {
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isPomFile = filePathNorm.includes('/pages/') || filePathNorm.endsWith('Page.ts') || filePathNorm.endsWith('Component.ts');
      const isSpecFile = filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/');
      if (!isPomFile && !isSpecFile) continue;

      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        let methodName = '';
        if (expr.isKind(SyntaxKind.PropertyAccessExpression)) {
          methodName = expr.getName();
        } else if (expr.isKind(SyntaxKind.Identifier)) {
          methodName = expr.getText();
        }

        if (methodName !== 'getByRole') continue;

        const args = call.getArguments();
        if (args.length === 0) continue;

        const roleArg = args[0];
        let roleVal = '';
        if (roleArg.isKind(SyntaxKind.StringLiteral) || roleArg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) {
          roleVal = roleArg.getLiteralText();
        }
        const roleLower = roleVal.toLowerCase();
        const interactiveRoles = new Set(['link', 'button', 'textbox', 'searchbox', 'combobox', 'tab', 'menuitem', 'checkbox', 'radio', 'switch', 'option']);
        if (!interactiveRoles.has(roleLower)) continue;

        let hasName = false;
        if (args.length >= 2 && args[1].isKind(SyntaxKind.ObjectLiteralExpression)) {
          const nameProp = args[1].getProperty('name');
          if (nameProp) {
            hasName = true;
          }
        }

        if (!hasName) {
          const stmt = call.getFirstAncestorByKind(SyntaxKind.ExpressionStatement) ||
                       call.getFirstAncestorByKind(SyntaxKind.GetAccessor) ||
                       call.getFirstAncestorByKind(SyntaxKind.VariableDeclaration) ||
                       call.getFirstAncestorByKind(SyntaxKind.PropertyDeclaration) ||
                       call.getFirstAncestorByKind(SyntaxKind.ReturnStatement);
          const stmtText = stmt ? stmt.getText() : call.getText();
          const hasContainerAnchor = /\.filter\(\s*\{\s*hasText:\s*(?:['"][^'"]+['"]|\/[^/]+\/)/.test(stmtText) ||
                                     /\/\*\s*\[LIVE_VERIFIED_UNLABELED\]\s*\*\//.test(stmtText) ||
                                     (expr.isKind(SyntaxKind.PropertyAccessExpression) &&
                                      !['page', 'this.page', 'this.root', 'this'].includes(expr.getExpression().getText()));
          if (!hasContainerAnchor) {
            this.addViolation(
              13,
              'No Naked Role Locators',
              sf,
              call,
              `Naked getByRole('${roleVal}') without an accessible { name: ... } option is strictly forbidden. It causes ambiguous matching on header/navigation links.`,
              `Specify the accessible name or regex: getByRole('${roleVal}', { name: /.../i }) or anchor to a container.`
            );
          }
        }
      }
    }  }

  // Rule 14: No Anti-Pattern Waits or Force Option (eslint-plugin-playwright: no-networkidle, no-wait-for-timeout, no-force-option)
  checkRule14_NoAntiPatternWaitsOrForce() {
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      if (filePathNorm.includes('/_qa/') || filePathNorm.endsWith('BasePage.ts') || filePathNorm.endsWith('BaseComponent.ts')) {
        continue;
      }
      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        if (!expr.isKind(SyntaxKind.PropertyAccessExpression)) continue;
        const methodName = expr.getName();
        const args = call.getArguments();

        if (methodName === 'waitForTimeout') {
          this.addViolation(
            14,
            'No Anti-Pattern Waits or Force',
            sf,
            call,
            'waitForTimeout() is banned (flaky arbitrary sleep).',
            'Use web-first assertions (await expect(locator).toBeVisible()) or waitForResponse/waitForLoadState("domcontentloaded").'
          );
        } else if (methodName === 'waitForLoadState' && args.length > 0) {
          const argText = args[0].getText();
          if (/['"]networkidle['"]/.test(argText)) {
            this.addViolation(
              14,
              'No Anti-Pattern Waits or Force',
              sf,
              call,
              'waitForLoadState("networkidle") is banned (hangs on SPAs with polling/analytics).',
              'Use web-first assertions on the expected UI state instead.'
            );
          }
        } else if (['click', 'dblclick', 'fill', 'check', 'uncheck', 'selectOption', 'hover'].includes(methodName)) {
          for (const arg of args) {
            if (arg.isKind(SyntaxKind.ObjectLiteralExpression)) {
              const forceProp = arg.getProperty('force');
              if (forceProp && /:\s*true\b/.test(forceProp.getText())) {
                this.addViolation(
                  14,
                  'No Anti-Pattern Waits or Force',
                  sf,
                  call,
                  `{ force: true } on ${methodName}() is banned (bypasses actionability checks and hides real UI bugs).`,
                  'Wait for overlays/animations to settle or interact with the blocking control.'
                );
              }
            }
          }
        }
      }
    }  }

  // Rule 15: No Conditional Logic / Conditional Expect in Spec Tests (eslint-plugin-playwright: no-conditional-in-test / no-conditional-expect)
  checkRule15_NoConditionalInTests() {
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isSpecFile = filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/');
      if (!isSpecFile || filePathNorm.includes('/_qa/')) continue;

      const ifStatements = sf.getDescendantsOfKind(SyntaxKind.IfStatement);
      for (const ifStmt of ifStatements) {
        if (/\bexpect\s*\(/.test(ifStmt.getText())) {
          this.addViolation(
            15,
            'No Conditional Expect in Tests',
            sf,
            ifStmt,
            'Conditional expect() inside if (...) in a test spec is banned because it can silently skip verification.',
            'Assert unconditionally using deterministic trace-grounded expectations.'
          );
        }
      }
    }  }

  // Rule 16: Prefer Web-First Assertions (eslint-plugin-playwright: prefer-web-first-assertions)
  checkRule16_PreferWebFirstAssertions() {
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isSpecFile = filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/');
      if (!isSpecFile || filePathNorm.includes('/_qa/')) continue;

      const callExpressions = sf.getDescendantsOfKind(SyntaxKind.CallExpression);
      for (const call of callExpressions) {
        const expr = call.getExpression();
        if (!expr.isKind(SyntaxKind.PropertyAccessExpression)) continue;
        const matcher = expr.getName();
        if (!['toBe', 'toEqual', 'toContain'].includes(matcher)) continue;
        const expectCall = expr.getExpression();
        if (!expectCall.isKind(SyntaxKind.CallExpression)) continue;
        const expectIdent = expectCall.getExpression();
        if (!expectIdent.isKind(SyntaxKind.Identifier) || expectIdent.getText() !== 'expect') continue;
        const expectArg = expectCall.getArguments()[0];
        if (!expectArg) continue;
        const argText = expectArg.getText();
        if (/\b(?:isVisible|isHidden|isEnabled|isDisabled|isChecked|textContent|innerText|inputValue|count)\s*\(/.test(argText)) {
          this.addViolation(
            16,
            'Prefer Web-First Assertions',
            sf,
            call,
            `Non-retrying assertion expect(...${matcher}()) on synchronous snapshot value (${argText.slice(0, 60)}) is flaky on SPAs.`,
            'Use auto-retrying web-first assertions: await expect(locator).toBeVisible(), toHaveText(), or toHaveCount().'
          );
        }
      }

      // Rule 16a: Reject vacuous empty-string text assertions like toContainText("") or positive toHaveText("")
      for (const call of sf.getDescendantsOfKind(SyntaxKind.CallExpression)) {
        const expr = call.getExpression();
        if (!expr.isKind(SyntaxKind.PropertyAccessExpression)) continue;
        const matcher = expr.getName();
        if (matcher !== 'toContainText' && matcher !== 'toHaveText') continue;
        const firstArg = call.getArguments()[0];
        if (!firstArg) continue;
        let isEmptyLit = false;
        if (firstArg.isKind(SyntaxKind.StringLiteral) || firstArg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) {
          isEmptyLit = firstArg.getLiteralValue().trim().length === 0;
        }
        if (!isEmptyLit) continue;
        // Allow expect(loc).not.toHaveText("") (explicit non-empty check), reject toContainText("") and positive toHaveText("")
        const recv = expr.getExpression();
        const isNegated = recv.isKind(SyntaxKind.PropertyAccessExpression) && recv.getName() === 'not';
        if (matcher === 'toHaveText' && isNegated) continue;
        this.addViolation(
          16,
          'No Empty Text Assertions',
          sf,
          call,
          `Empty text assertion .${matcher}("") is vacuous and can pass without verifying real UI text.`,
          `Provide a non-empty expected string or RegExp literal for .${matcher}(...).`
        );
      }
    }

    // Rule 16b: Reject expect(<collection>).toBeVisible() on 0x0 / hidden collection containers
    let nonVisible = [];
    try {
      if (process.env.QA_NON_VISIBLE_TARGETS) {
        const parsed = JSON.parse(process.env.QA_NON_VISIBLE_TARGETS);
        if (Array.isArray(parsed)) nonVisible = parsed;
      }
    } catch (_) {}
    if (nonVisible.length > 0) {
      const nvPairs = new Set(nonVisible.map(t => `${String(t.role || '').toLowerCase()}:${String(t.name || '').toLowerCase()}`));
      const nvProps = new Set();
      for (const sf of this.filesToValidate) {
        const fp = sf.getFilePath().replace(/\\/g, '/');
        if (!(fp.includes('/pages/') || fp.endsWith('Page.ts') || fp.endsWith('Component.ts'))) continue;
        const text = sf.getText();
        for (const t of nonVisible) {
          const r = String(t.role || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
          const n = String(t.name || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
          const propRe = new RegExp(`(?:readonly\\s+|get\\s+|this\\.)(\\w+)[^;\\n]*getByRole\\(\\s*['"]${r}['"]\\s*,\\s*\\{[^}]*name\\s*:\\s*['"]${n}['"]`, 'gi');
          let pm;
          while ((pm = propRe.exec(text)) !== null) nvProps.add(pm[1]);
        }
      }
      for (const sf of this.filesToValidate) {
        const fp = sf.getFilePath().replace(/\\/g, '/');
        if (!(fp.endsWith('.spec.ts') || fp.includes('/tests/')) || fp.includes('/_qa/')) continue;
        for (const call of sf.getDescendantsOfKind(SyntaxKind.CallExpression)) {
          const expr = call.getExpression();
          if (!expr.isKind(SyntaxKind.PropertyAccessExpression) || expr.getName() !== 'toBeVisible') continue;
          const expectCall = expr.getExpression();
          if (!expectCall.isKind(SyntaxKind.CallExpression)) continue;
          const expectIdent = expectCall.getExpression();
          if (!expectIdent.isKind(SyntaxKind.Identifier) || expectIdent.getText() !== 'expect') continue;
          const arg = expectCall.getArguments()[0];
          if (!arg) continue;
          const argText = arg.getText();
          if (/\.getByRole\(\s*['"](?:listitem|row|treeitem|link|heading)['"]/i.test(argText)) continue;
          const propHit = Array.from(nvProps).some(p => new RegExp(`\\b${p}\\b$`).test(argText));
          let directHit = false;
          const dm = argText.match(/getByRole\(\s*['"](list|table|grid|tree)['"]\s*,\s*\{[^}]*name\s*:\s*['"]([^'"]+)['"]/i);
          if (dm && nvPairs.has(`${dm[1].toLowerCase()}:${dm[2].toLowerCase()}`)) directHit = true;
          if (propHit || directHit) {
            this.addViolation(
              16,
              'Non-Visible Collection Container Assertion',
              sf,
              call,
              `toBeVisible() on bare collection container '${argText}' will fail because the container had 0x0 or hidden geometry in the trace.`,
              `Assert visibility on its visible child items instead (e.g. .getByRole('listitem').first() or .getByRole('row').first()).`
            );
          }
        }
      }
    }
  }

  // Rule 17: No Tautology URL Assertions (e.g. toHaveURL(/\//i) or toHaveURL(/.*/))
  checkRule17_NoTautologyUrlAssertions() {
    const TAUTOLOGY_URL_RE = /^\/(?:\\\/|\.\*|\.\+)\/[a-z]*$/i;
    for (const sf of this.filesToValidate) {
      const filePathNorm = sf.getFilePath().replace(/\\/g, '/');
      const isSpecFile = filePathNorm.endsWith('.spec.ts') || filePathNorm.includes('/tests/');
      if (!isSpecFile) continue;
      for (const call of sf.getDescendantsOfKind(SyntaxKind.CallExpression)) {
        const expr = call.getExpression();
        if (!expr.isKind(SyntaxKind.PropertyAccessExpression)) continue;
        if (expr.getName() !== 'toHaveURL') continue;
        const args = call.getArguments();
        if (args.length === 0) continue;
        const argText = args[0].getText().trim();
        if (TAUTOLOGY_URL_RE.test(argText)) {
          this.addViolation(
            17,
            'Tautology URL Assertion',
            sf,
            call,
            `Unanchored tautology URL regex ${argText} matches any URL and masks navigation failures.`,
            `Use an anchored root URL regex (/^https?:\\/\\/[^/]+\\/?$/i) or a specific route path.`
          );
        }
      }
    }
  }

  // Run all 17 rules and return violations
  validateAll() {
    this.checkRule1_Diagnostics();
    this.checkRule2_RelativeImports();
    this.checkRule3_NoRawSelectors();
    this.checkRule4_NoRawSpecLocators();
    this.checkRule5_StrictPomInheritance();
    this.checkRule6_NoEphemeralIds();
    this.checkRule7_NoUnawaitedPromises();
    this.checkRule8_ZeroStaticData();
    this.checkRule9_NoAnyTypes();
    this.checkRule10_ZeroProprietaryImports();
    this.checkRule11_HydrationBeforeClicks();
    this.checkRule12_NoAmbiguousMutatedRoles();
    this.checkRule13_NoNakedRoleLocators();
    this.checkRule14_NoAntiPatternWaitsOrForce();
    this.checkRule15_NoConditionalInTests();
    this.checkRule16_PreferWebFirstAssertions();
    this.checkRule17_NoTautologyUrlAssertions();
    return this.violations;
  }
}

// --- Main CLI Execution Flow ---

function main() {
  const rawArgs = process.argv.slice(2);
  const idiomaticMode = rawArgs.includes('--idiomatic') || process.env.QA_EMIT_STYLE === 'idiomatic';
  const args = rawArgs.filter(a => a !== '--idiomatic');
  const tsConfigFilePath = path.resolve(process.cwd(), 'tsconfig.json');

  const project = new Project({
    tsConfigFilePath: fs.existsSync(tsConfigFilePath) ? tsConfigFilePath : undefined,
    skipAddingFilesFromTsConfig: true,
    compilerOptions: {
      // Generated sources run in this repository's ESM Playwright package.
      // Keep import.meta and extensionless TypeScript imports checked together.
      module: ModuleKind.ESNext,
      moduleResolution: ModuleResolutionKind.Bundler,
      strict: true,
      skipLibCheck: true,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
      noEmit: true
    }
  });

  // Always preload BasePage and BaseComponent if present on disk
  const outputRoot = path.resolve(process.env.QA_WORKSPACE_OUTPUT || 'output');
  const basePagePath = path.join(outputRoot, 'pages/BasePage.ts');
  const baseComponentPath = path.join(outputRoot, 'pages/BaseComponent.ts');
  if (fs.existsSync(basePagePath)) {
    const norm = basePagePath.replace(/\\/g, '/');
    if (!project.getSourceFile(norm)) {
      project.addSourceFileAtPath(basePagePath);
    }
  }
  if (fs.existsSync(baseComponentPath)) {
    const norm = baseComponentPath.replace(/\\/g, '/');
    if (!project.getSourceFile(norm)) {
      project.addSourceFileAtPath(baseComponentPath);
    }
  }

  // Always preload fixtures if present on disk
  const fixturesDir = path.join(outputRoot, 'fixtures');
  const fixtureFiles = findFilesRecursive(fixturesDir, /\.ts$/);
  for (const f of fixtureFiles) {
    const norm = f.replace(/\\/g, '/');
    if (!project.getSourceFile(norm)) {
      project.addSourceFileAtPath(f);
    }
  }

  let filesToValidate = [];
  let modeName = '';

  if (args.length === 0) {
    // Mode A: Project Suite Scan
    modeName = 'Project Suite Scan';
    const pagesDir = path.join(outputRoot, 'pages');
    const testsDir = path.join(outputRoot, 'tests');

    const pageFiles = findFilesRecursive(pagesDir, /\.ts$/);
    const specFiles = findFilesRecursive(testsDir, /\.spec\.ts$/);

    // Identify generated files excluding base POM classes
    const generatedPages = pageFiles.filter(f => {
      const base = path.basename(f);
      return base !== 'BasePage.ts' && base !== 'BaseComponent.ts';
    });

    if (generatedPages.length === 0 && specFiles.length === 0) {
      // Validate BasePage and BaseComponent if present to guarantee clean baseline
      const baseFiles = [basePagePath, baseComponentPath].filter(f => fs.existsSync(f));
      for (const f of baseFiles) {
        const norm = f.replace(/\\/g, '/');
        const sf = project.getSourceFile(norm) || project.addSourceFileAtPath(f);
        filesToValidate.push(sf);
      }
      if (filesToValidate.length > 0) {
        const validator = new AstValidator(project, filesToValidate, false);
        const violations = validator.validateAll();
        if (violations.length > 0) {
          printViolations(violations, 'Baseline Scan');
          process.exit(1);
        }
      }
      console.log('AST_VALIDATOR: No generated files found in output/. Project baseline is clean.');
      process.exit(0);
    }

    const allFiles = [...pageFiles, ...specFiles];
    for (const f of allFiles) {
      const norm = f.replace(/\\/g, '/');
      const sf = project.getSourceFile(norm) || project.addSourceFileAtPath(f);
      filesToValidate.push(sf);
    }
  } else if (args.length === 1) {
    // Mode C: Targeted Single Spec / Journey Validation
    modeName = 'Targeted Spec Validation';
    const specPath = path.resolve(args[0]);

    if (!fs.existsSync(specPath)) {
      console.error(`ERROR: Spec file not found: ${specPath}`);
      process.exit(1);
    }

    const specContent = fs.readFileSync(specPath, 'utf8');

    // Preload all POM files in output/pages so relative imports resolve cleanly
    const pagesDir = path.join(outputRoot, 'pages');
    const pageFiles = findFilesRecursive(pagesDir, /\.ts$/);
    for (const f of pageFiles) {
      const norm = f.replace(/\\/g, '/');
      if (!project.getSourceFile(norm)) {
        project.addSourceFileAtPath(f);
      }
    }

    // Preload fixtures if present
    const fixturesDir = path.join(outputRoot, 'fixtures');
    const fixtureFiles = findFilesRecursive(fixturesDir, /\.ts$/);
    for (const f of fixtureFiles) {
      const norm = f.replace(/\\/g, '/');
      if (!project.getSourceFile(norm)) {
        project.addSourceFileAtPath(f);
      }
    }

    let subfolder = 'tests';
    const normPath = specPath.replace(/\\/g, '/');
    if (normPath.includes('/journeys/') || normPath.includes('.journey.')) {
      subfolder = 'tests/journeys';
    } else if (normPath.includes('/api/')) {
      subfolder = 'tests/api';
    } else if (normPath.includes('/adversarial/') || normPath.includes('.adversarial.')) {
      subfolder = 'tests/adversarial';
    } else if (normPath.includes('/visual/') || normPath.includes('.visual.')) {
      subfolder = 'tests/visual';
    }
    const canonicalSpecPath = getCanonicalPath(specPath, subfolder);
    const specSf = project.createSourceFile(canonicalSpecPath, specContent, { overwrite: true });
    filesToValidate = [specSf];
  } else if (args.length === 2) {
    // Mode B: Targeted Pair Validation
    modeName = 'Targeted Pair Validation';
    const pomPath = path.resolve(args[0]);
    const specPath = path.resolve(args[1]);

    if (!fs.existsSync(pomPath)) {
      console.error(`ERROR: POM file not found: ${pomPath}`);
      process.exit(1);
    }
    if (!fs.existsSync(specPath)) {
      console.error(`ERROR: Spec file not found: ${specPath}`);
      process.exit(1);
    }

    const pomContent = fs.readFileSync(pomPath, 'utf8');
    const specContent = fs.readFileSync(specPath, 'utf8');

    // Canonical in-memory mapping to solve .temp relative import trap
    const canonicalPomPath = getCanonicalPath(pomPath, 'pages');
    const canonicalSpecPath = getCanonicalPath(specPath, 'tests');

    const pomSf = project.createSourceFile(canonicalPomPath, pomContent, { overwrite: true });
    const specSf = project.createSourceFile(canonicalSpecPath, specContent, { overwrite: true });

    filesToValidate = [pomSf, specSf];
  } else {
    console.error('Usage:');
    console.error('  Mode A (Suite):       node validators/ast_validator.js');
    console.error('  Mode B (Targeted):    node validators/ast_validator.js <pom_path> <spec_path>');
    console.error('  Mode C (Single Spec): node validators/ast_validator.js <spec_path>');
    process.exit(1);
  }

  const validator = new AstValidator(project, filesToValidate, args.length >= 1, idiomaticMode);
  const violations = validator.validateAll();

  // Rule 10: Exit Code Semantics & Diagnostic Output
  if (violations.length === 0) {
    console.log(`AST_VALIDATION_SUCCESS: [${modeName}] All ${filesToValidate.length} file(s) passed 12/12 AST gatekeeper rules.`);
    process.exit(0);
  } else {
    printViolations(violations, modeName);
    process.exit(1);
  }
}

main();
