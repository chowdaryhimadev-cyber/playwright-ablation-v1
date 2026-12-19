/** Exact source outside semantic locator arguments and assertion statements. */
import { Project, SyntaxKind } from 'ts-morph';
import fs from 'node:fs';
const methods = new Set(['getByRole', 'getByTitle', 'getByTestId', 'getByLabel',
  'getByPlaceholder', 'getByAltText', 'getByText']);

function inspect(text) {
  if (/\btest\.(?:skip|fixme|only)\b/.test(text)) {
    throw new Error('Automated patches are forbidden from adding test.skip, test.fixme, or test.only');
  }
  const project = new Project({ useInMemoryFileSystem: true });
  const source = project.createSourceFile('/repair.ts', text);
  if (source.getPreEmitDiagnostics().some(diagnostic => diagnostic.getCode() < 2000))
    throw new Error('Invalid repair syntax');
  const expectNames = new Set(['expect']);
  for (const declaration of source.getImportDeclarations()) {
    for (const named of declaration.getNamedImports()) {
      if (named.getName() === 'expect') expectNames.add(named.getAliasNode()?.getText() || 'expect');
    }
  }
  function assertionRoot(node) {
    if (node.isKind(SyntaxKind.Identifier)) return expectNames.has(node.getText());
    if (node.isKind(SyntaxKind.PropertyAccessExpression)) return assertionRoot(node.getExpression());
    if (node.isKind(SyntaxKind.CallExpression)) return assertionRoot(node.getExpression());
    return false;
  }
  const assertions = [];
  const protectedRanges = [];
  for (const call of source.getDescendantsOfKind(SyntaxKind.CallExpression)) {
    if (assertionRoot(call.getExpression())) {
      const statement = call.getFirstAncestorByKind(SyntaxKind.ExpressionStatement);
      if (!statement) throw new Error('Unsupported assertion context');
      const start = statement.getFullStart(), end = statement.getEnd();
      protectedRanges.push({ start, end });
      assertions.push(text.slice(start, end));
    }
  }
  const spans = [];
  function staticValue(node) {
    if ([SyntaxKind.StringLiteral, SyntaxKind.RegularExpressionLiteral, SyntaxKind.TrueKeyword,
      SyntaxKind.FalseKeyword, SyntaxKind.NumericLiteral].includes(node.getKind())) return true;
    if (node.isKind(SyntaxKind.ObjectLiteralExpression)) return node.getProperties().every(property =>
      property.isKind(SyntaxKind.PropertyAssignment) && staticValue(property.getInitializerOrThrow()));
    return false;
  }
  for (const call of source.getDescendantsOfKind(SyntaxKind.CallExpression)) {
    const expression = call.getExpression();
    if (!expression.isKind(SyntaxKind.PropertyAccessExpression) || !methods.has(expression.getName())) continue;
    const start = call.getStart(), end = call.getEnd();
    if (protectedRanges.some(range => start < range.end && end > range.start)) continue;
    const args = call.getArguments();
    if (!args.length || !args.every(staticValue)) continue;
    spans.push({ start, end, receiver: expression.getExpression().getText(), method: expression.getName() });
  }
  let masked = text;
  for (const span of [...spans].sort((a,b) => b.start - a.start))
    masked = masked.slice(0, span.start) + `__SEMANTIC_LOCATOR__(${span.receiver},${span.method})` + masked.slice(span.end);
  return { masked, assertions, count: spans.length };
}

function normAssertion(s) {
  return s.split('\n').filter(l => !/^\s*\/\//.test(l)).join(' ').replace(/\s+/g, ' ').trim();
}
const STRONG = new Set(['toHaveValue', 'toHaveText', 'toContainText', 'toBeChecked', 'toHaveURL',
  'toHaveCount', 'toHaveAttribute', 'toMatch']);
function parseAssertion(s) {
  const m = /^\s*(?:await\s+)?expect(?:\.\w+)?\(([\s\S]*)\)\s*\.(not\.)?(to\w+)\(/.exec(s);
  return m ? { locator: m[1].trim(), negated: !!m[2], matcher: m[3] } : null;
}
function nonWeakened(oldA, candA) {
  const o = parseAssertion(oldA), c = parseAssertion(candA);
  if (!o || !c || o.locator !== c.locator) return false;
  return (STRONG.has(c.matcher) && !c.negated) || (c.matcher === 'toBeVisible' && c.negated);
}
function monotonic(old, candidate) {
  const o = old.assertions.map(normAssertion), c = candidate.assertions.map(normAssertion);
  if (c.length < o.length) return false;
  const pool = [...c];
  for (const a of o) {
    const idx = pool.indexOf(a);
    if (idx >= 0) { pool.splice(idx, 1); continue; }
    const j = pool.findIndex(x => nonWeakened(a, x));
    if (j < 0) return false;
    pool.splice(j, 1);
  }
  return true;
}

try {
  const { before, after, mode = 'locator_only' } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const old = inspect(before), candidate = inspect(after);
  if (mode === 'monotonic_spec') {
    const assertions_unchanged = JSON.stringify(old.assertions) === JSON.stringify(candidate.assertions);
    const passed = before !== after && monotonic(old, candidate);
    process.stdout.write(JSON.stringify({ passed, assertions_unchanged, mode }));
    process.exit(0);
  }
  const assertions_unchanged = JSON.stringify(old.assertions) === JSON.stringify(candidate.assertions);
  const passed = before !== after && old.count > 0 && old.count === candidate.count
    && old.masked === candidate.masked && assertions_unchanged;
  process.stdout.write(JSON.stringify({ passed, assertions_unchanged }));
} catch { process.stderr.write('Repair integrity inspection failed'); process.exitCode = 2; }
