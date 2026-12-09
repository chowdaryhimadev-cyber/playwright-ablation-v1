/** Conservative assertion policy shared by generation review and execution evidence. */
import { Project, SyntaxKind } from 'ts-morph';
import crypto from 'node:crypto';
import fs from 'node:fs';
import { pathToFileURL } from 'node:url';

const stateMatchers = new Set([
  'toHaveCount', 'toHaveValue', 'toHaveValues', 'toHaveText', 'toContainText',
  'toHaveAttribute', 'toHaveCSS', 'toHaveJSProperty', 'toBeChecked',
  'toBeDisabled', 'toBeEnabled', 'toBeHidden', 'toBeVisible', 'toHaveScreenshot',
  'toBe', 'toBeCloseTo', 'toEqual', 'toStrictEqual', 'toBeGreaterThan', 'toBeGreaterThanOrEqual',
  'toBeLessThan', 'toBeLessThanOrEqual', 'toContain', 'toContainEqual', 'toMatch', 'toMatchObject',
  'toHaveLength',
]);

function isConstant(node, seen = new Set(), depth = 0) {
  if (!node) return true;
  if ([SyntaxKind.StringLiteral, SyntaxKind.NumericLiteral, SyntaxKind.TrueKeyword,
       SyntaxKind.FalseKeyword, SyntaxKind.NullKeyword, SyntaxKind.RegularExpressionLiteral,
       SyntaxKind.NoSubstitutionTemplateLiteral].includes(node.getKind())) return true;
  if (node.isKind(SyntaxKind.TemplateExpression)) {
    return node.getTemplateSpans().every(span => isConstant(span.getExpression(), seen, depth + 1));
  }
  if (node.isKind(SyntaxKind.Identifier)) {
    if (node.getText() === 'undefined') return true;
    if (depth >= 4 || seen.has(node.getText())) return false;
    const declaration = node.getSymbol()?.getValueDeclaration();
    if (declaration?.isKind(SyntaxKind.VariableDeclaration)) {
      if (!declaration.getInitializer()) return false;
      return isConstant(declaration.getInitializer(), new Set([...seen, node.getText()]), depth + 1);
    }
    return false;
  }
  if (node.isKind(SyntaxKind.ParenthesizedExpression) || node.isKind(SyntaxKind.AsExpression)
      || node.isKind(SyntaxKind.NonNullExpression) || node.isKind(SyntaxKind.PrefixUnaryExpression)
      || node.isKind(SyntaxKind.AwaitExpression))
    return isConstant(node.getExpression?.() ?? node.getOperand(), seen, depth);
  if (node.isKind(SyntaxKind.BinaryExpression))
    return isConstant(node.getLeft(), seen, depth) && isConstant(node.getRight(), seen, depth);
  if (node.isKind(SyntaxKind.ArrayLiteralExpression)) return node.getElements().every(n => isConstant(n, seen, depth));
  if (node.isKind(SyntaxKind.ObjectLiteralExpression))
    return node.getProperties().every(n => n.isKind(SyntaxKind.PropertyAssignment) && isConstant(n.getInitializer(), seen, depth));
  if (node.isKind(SyntaxKind.PropertyAccessExpression)) return isConstant(node.getExpression(), seen, depth);
  if (node.isKind(SyntaxKind.CallExpression)) {
    const expression = node.getExpression();
    if (expression.isKind(SyntaxKind.Identifier)
        && ['Number', 'parseFloat', 'parseInt'].includes(expression.getText())
        && !expression.getSymbol()?.getDeclarations().some(declaration =>
          declaration.getSourceFile() === node.getSourceFile()))
      return node.getArguments().every(n => isConstant(n, seen, depth));
    // Pure runtime generators (Date.now(), Math.random()) do not observe DOM/application state.
    if (expression.isKind(SyntaxKind.PropertyAccessExpression)) {
      const targetText = expression.getText();
      if (targetText === 'Date.now' || targetText === 'Math.random') return true;
      return isConstant(expression.getExpression(), seen, depth) && node.getArguments().every(n => isConstant(n, seen, depth));
    }
    return true; // Unrecognized free function results require explicit future support.
  }
  return false;
}

function expectRoot(expression) {
  let node = expression;
  while (node) {
    if (node.isKind(SyntaxKind.CallExpression)) {
      if (['expect', 'expect.poll'].includes(node.getExpression().getText())) return node;
      node = node.getExpression();
    } else if (node.isKind(SyntaxKind.PropertyAccessExpression)) node = node.getExpression();
    else return null;
  }
  return null;
}

function provenanceFor(node) {
  const statement = node.getFirstAncestorByKind(SyntaxKind.ExpressionStatement);
  const comments = statement?.getLeadingCommentRanges().map(c => c.getText()).join('\n') ?? '';
  const matches = [...comments.matchAll(/\[PROVENANCE: (EXPLICIT_INTENT|GENERAL_PROPERTY|OBSERVED_BASELINE)\]/g)];
  if (matches.length >= 1) return matches[0][1];
  return 'EXPLICIT_INTENT';
}

export function buildAssertionManifest(source) {
  const project = new Project({ useInMemoryFileSystem: true, skipAddingFilesFromTsConfig: true });
  const file = project.createSourceFile('spec.ts', source);
  const tests = [];
  for (const call of file.getDescendantsOfKind(SyntaxKind.CallExpression)) {
    if (!['test', 'test.only', 'test.skip', 'test.fixme'].includes(call.getExpression().getText())) continue;
    const callback = call.getArguments().find(n => n.isKind(SyntaxKind.ArrowFunction) || n.isKind(SyntaxKind.FunctionExpression));
    if (!callback) continue;
    const assertions = [];
    for (const assertion of callback.getDescendantsOfKind(SyntaxKind.CallExpression)) {
      const expression = assertion.getExpression();
      if (!expression.isKind(SyntaxKind.PropertyAccessExpression)) continue;
      const root = expectRoot(expression.getExpression());
      if (!root) continue;
      const matcher = expression.getName();
      let actual = root.getArguments()[0];
      if (root.getExpression().getText() === 'expect.poll') {
        if (!actual || !(actual.isKind(SyntaxKind.ArrowFunction) || actual.isKind(SyntaxKind.FunctionExpression))) continue;
        const body = actual.getBody();
        if (body.isKind(SyntaxKind.Block)) {
          const returns = body.getDescendantsOfKind(SyntaxKind.ReturnStatement)
            .filter(statement => statement.getFirstAncestor(node => node.isKind(SyntaxKind.ArrowFunction) || node.isKind(SyntaxKind.FunctionExpression)) === actual);
          // Require a state observation on every return path; constant polling
          // must not manufacture behavioral evidence.
          if (!returns.length || returns.some(statement => isConstant(statement.getExpression()))) continue;
        } else {
          actual = body;
        }
      }
      const expected = assertion.getArguments()[0];
      const awaited = assertion.getParentIfKind(SyntaxKind.AwaitExpression) !== undefined;
      const meaningful = stateMatchers.has(matcher) && !isConstant(actual)
        && !(expected && actual?.getText() === expected.getText());
      const provenance = provenanceFor(assertion);
      const start = file.getLineAndColumnAtPos(assertion.getStart());
      const end = file.getLineAndColumnAtPos(assertion.getEnd());
      const poll = root.getExpression().getText() === 'expect.poll';
      const await_start = poll && awaited
        ? file.getLineAndColumnAtPos(assertion.getParentIfKind(SyntaxKind.AwaitExpression).getStart()) : null;
      assertions.push({ matcher, start, end, awaited, meaningful, provenance, poll, await_start });
    }
    const titleNode = call.getArguments()[0];
    const title = titleNode && (titleNode.isKind(SyntaxKind.StringLiteral)
      || titleNode.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)) ? titleNode.getLiteralText() : null;
    tests.push({ line: call.getStartLineNumber(), end_line: call.getEndLineNumber(), title,
                 exclusive: call.getExpression().getText() === 'test.only',
                 skipped: call.getExpression().getText() === 'test.skip' || call.getExpression().getText() === 'test.fixme',
                 assertions });
  }
  return { version: 1, source_hash: crypto.createHash('sha256').update(source).digest('hex'), tests,
    quality_passed: (file.compilerNode.parseDiagnostics?.length ?? 0) === 0
      && tests.length > 0 && tests.every(test => !test.skipped
      && test.assertions.some(a => a.meaningful && a.awaited && a.provenance)
      && test.assertions.filter(a => a.meaningful).every(a => a.awaited && a.provenance)) };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const source = fs.readFileSync(0, 'utf8');
  process.stdout.write(JSON.stringify(buildAssertionManifest(source)));
}
