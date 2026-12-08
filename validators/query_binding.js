/** Preserve original locator call bytes inside an explicit, synchronous source marker. */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Project, SyntaxKind } from 'ts-morph';

export function markerShape(call) {
  if (!call?.isKind(SyntaxKind.CallExpression) || call.getExpression().getText() !== 'withObservedQuery') return null;
  const args = call.getArguments();
  if (args.length !== 3 || args[0].getText() !== 'this.page'
      || !args[1].isKind(SyntaxKind.ObjectLiteralExpression)
      || args[1].getProperties().length !== 2 || !args[2].isKind(SyntaxKind.ArrowFunction)
      || args[2].getParameters().length || args[2].isAsync()) return null;
  const properties = args[1].getProperties();
  if (!properties.every(p => p.isKind(SyntaxKind.PropertyAssignment))) return null;
  const file = args[1].getProperty('file'), id = args[1].getProperty('id');
  if (file?.getInitializer()?.getText() !== 'import.meta.url'
      || !id?.getInitializer()?.isKind(SyntaxKind.StringLiteral)
      || !/^q[0-9]+$/.test(id.getInitializer().getLiteralValue())) return null;
  const locator = args[2].getBody();
  return locator.isKind(SyntaxKind.CallExpression) ? { id: id.getInitializer().getLiteralValue(), locator } : null;
}

export function bindQueries(source, helperImport) {
  const project = new Project({ useInMemoryFileSystem: true });
  const file = project.createSourceFile('/pom.ts', source);
  if (file.getPreEmitDiagnostics().some(item => item.getCode() < 2000)) throw new Error('Invalid POM syntax');
  const markers = file.getDescendantsOfKind(SyntaxKind.CallExpression)
    .filter(call => call.getExpression().getText() === 'withObservedQuery');
  const ids = new Set();
  for (const marker of markers) {
    const shape = markerShape(marker);
    if (!shape || ids.has(shape.id)) throw new Error('Invalid or duplicate query marker');
    ids.add(shape.id);
  }
  const imports = file.getImportDeclarations().filter(declaration => declaration.getNamedImports()
    .some(named => named.getName() === 'withObservedQuery'));
  if (imports.length > 1 || imports.some(declaration => declaration.getModuleSpecifierValue() !== helperImport)
      || imports.some(declaration => declaration.getNamedImports().some(named => named.getName() === 'withObservedQuery'
        && (named.getAliasNode() || named.isTypeOnly()))) || (markers.length && imports.length !== 1))
    throw new Error('Ambiguous query marker import');
  const calls = file.getDescendantsOfKind(SyntaxKind.CallExpression).filter(call => {
    if (!call.getExpression().isKind(SyntaxKind.PropertyAccessExpression)
        || call.getExpression().getText() !== 'this.getByRole') return false;
    const parent = call.getParent();
    if (parent.isKind(SyntaxKind.ReturnStatement)) {
      const body = parent.getParent(), getter = body?.getParent();
      return getter?.isKind(SyntaxKind.GetAccessor) && body.getStatements().length === 1;
    }
    return parent.isKind(SyntaxKind.PropertyDeclaration) && parent.isReadonly() && parent.getInitializer() === call;
  });
  const edits = [];
  let ordinal = 0;
  for (const call of calls) {
    const args = call.getArguments();
    if (args.length !== 2 || !args[0].isKind(SyntaxKind.StringLiteral)
        || !args[1].isKind(SyntaxKind.ObjectLiteralExpression)) continue;
    const names = new Set();
    const valid = args[1].getProperties().every(property => {
      if (!property.isKind(SyntaxKind.PropertyAssignment)
          || property.getNameNode().isKind(SyntaxKind.ComputedPropertyName) || names.has(property.getName())) return false;
      names.add(property.getName());
      return [SyntaxKind.StringLiteral, SyntaxKind.TrueKeyword, SyntaxKind.FalseKeyword, SyntaxKind.NumericLiteral]
        .includes(property.getInitializer()?.getKind());
    });
    if (!valid) continue;
    while (ids.has('q' + ordinal)) ordinal++;
    const id = 'q' + ordinal++; ids.add(id);
    edits.push({ start: call.getStart(), end: call.getEnd(), text:
      `withObservedQuery(this.page, { file: import.meta.url, id: ${JSON.stringify(id)} }, () => ${call.getText()})` });
  }
  let result = source;
  for (const edit of edits.sort((a, b) => b.start - a.start))
    result = result.slice(0, edit.start) + edit.text + result.slice(edit.end);
  if (edits.length && !imports.length) result = `import { withObservedQuery } from ${JSON.stringify(helperImport)};\n` + result;
  return result;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const input = JSON.parse(fs.readFileSync(0, 'utf8'));
    if (typeof input.source !== 'string' || typeof input.helper_import !== 'string'
        || !input.helper_import.startsWith('.')) throw new Error('Invalid binding input');
    process.stdout.write(JSON.stringify({ source: bindQueries(input.source, input.helper_import) }));
  } catch (error) {
    process.stderr.write('POM query binding rejected: ' + (error?.message || 'unknown binding error'));
    process.exitCode = 2;
  }
}
