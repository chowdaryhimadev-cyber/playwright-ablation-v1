/** Bind awaited locator actions without changing method/argument evaluation order. */
import fs from 'node:fs';
import { Project, SyntaxKind } from 'ts-morph';

const methods = new Set(['click', 'dblclick', 'fill', 'check', 'uncheck', 'setChecked',
  'selectOption', 'press', 'hover', 'dragTo']);
const queries = new Set(['getByRole', 'getByLabel', 'getByPlaceholder', 'getByText', 'getByTestId',
  'getByTitle', 'getByAltText']);

function locatorReceiver(node, depth = 0) {
  if (!node || depth > 4) return false;
  if (node.isKind(SyntaxKind.ParenthesizedExpression)) return locatorReceiver(node.getExpression(), depth + 1);
  if (node.isKind(SyntaxKind.PropertyAccessExpression)) return !node.hasQuestionDotToken();
  if (node.isKind(SyntaxKind.CallExpression)) {
    const expression = node.getExpression();
    return !node.hasQuestionDotToken() && expression.isKind(SyntaxKind.PropertyAccessExpression)
      && !expression.hasQuestionDotToken() && queries.has(expression.getName());
  }
  if (node.isKind(SyntaxKind.Identifier)) {
    const declaration = node.getSymbol()?.getValueDeclaration();
    return declaration?.isKind(SyntaxKind.VariableDeclaration)
      && declaration.getVariableStatement()?.getDeclarationKind() === 'const'
      && locatorReceiver(declaration.getInitializer(), depth + 1);
  }
  return false;
}

try {
  const { source, helper_import } = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (typeof source !== 'string' || typeof helper_import !== 'string' || !helper_import.startsWith('.'))
    throw new Error('Invalid action binding input');
  const project = new Project({ useInMemoryFileSystem: true });
  const file = project.createSourceFile('/actions.ts', source);
  if (file.compilerNode.parseDiagnostics?.length) throw new Error('Invalid action syntax');
  const imports = file.getImportDeclarations().filter(declaration => declaration.getNamedImports()
    .some(named => named.getName() === 'prepareTracedAction'));
  if (imports.length > 1 || imports.some(declaration => declaration.getModuleSpecifierValue() !== helper_import
      || declaration.isTypeOnly() || declaration.getNamedImports().some(named => named.getName() === 'prepareTracedAction'
        && (named.getAliasNode() || named.isTypeOnly())))) throw new Error('Ambiguous action helper import');
  const names = file.getDescendantsOfKind(SyntaxKind.Identifier).filter(node => node.getText() === 'prepareTracedAction');
  if (names.some(node => {
    const declarations = node.getSymbol()?.getDeclarations() ?? [];
    return declarations.length !== 1 || !declarations[0].isKind(SyntaxKind.ImportSpecifier);
  })) throw new Error('Action helper name collision');
  const edits = [];
  for (const call of file.getDescendantsOfKind(SyntaxKind.CallExpression)) {
    const expression = call.getExpression();
    if (!call.getParent()?.isKind(SyntaxKind.AwaitExpression) || call.hasQuestionDotToken()
        || call.getTypeArguments().length || !expression.isKind(SyntaxKind.PropertyAccessExpression)
        || expression.hasQuestionDotToken() || !methods.has(expression.getName())
        || !locatorReceiver(expression.getExpression())) continue;
    const open = call.getFirstChildByKind(SyntaxKind.OpenParenToken);
    const close = call.getLastChildByKind(SyntaxKind.CloseParenToken);
    if (!open || !close) throw new Error('Unresolved action argument span');
    edits.push({ start: call.getStart(), end: call.getEnd(), text:
      `prepareTracedAction(${expression.getExpression().getText()}, ${JSON.stringify(expression.getName())})`
      + '(' + source.slice(open.getEnd(), close.getStart()) + ')' });
  }
  let bound = source;
  for (const edit of edits.sort((a, b) => b.start - a.start))
    bound = bound.slice(0, edit.start) + edit.text + bound.slice(edit.end);
  if (edits.length && !imports.length)
    bound = `import { prepareTracedAction } from ${JSON.stringify(helper_import)};\n` + bound;
  process.stdout.write(JSON.stringify({ source: bound }));
} catch (error) {
  process.stderr.write('Generated action binding rejected: ' + (error?.message || 'unknown error'));
  process.exitCode = 2;
}
