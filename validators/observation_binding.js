/** Change only the imported test fixture; preserve test bodies and assertions byte-for-byte. */
import { Project } from 'ts-morph';
import fs from 'node:fs';

try {
  const { source, helper_import } = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (typeof source !== 'string' || typeof helper_import !== 'string'
      || !helper_import.startsWith('.')) throw new Error('Invalid binding input');
  const project = new Project({ useInMemoryFileSystem: true });
  const file = project.createSourceFile('/binding.ts', source);
  if (file.getPreEmitDiagnostics().some(item => item.getCode() < 2000))
    throw new Error('Invalid source syntax');
  const imports = file.getImportDeclarations();
  const bound = imports.filter(item => item.getModuleSpecifierValue() === helper_import
    && item.getNamedImports().some(named => named.getName() === 'test'));
  const providers = imports.filter(item => item.getModuleSpecifierValue() === '@playwright/test'
    && item.getNamedImports().some(named => named.getName() === 'test' && !named.isTypeOnly()));
  if (bound.length > 1 || providers.length > 1 || (providers.length === 1 && providers[0].isTypeOnly()))
    throw new Error('Ambiguous test fixture provider');
  if (bound.length === 1 && providers.length === 0) {
    process.stdout.write(JSON.stringify({ source }));
  } else if (providers.length === 1) {
    const declaration = providers[0];
    const named = declaration.getNamedImports().find(item => item.getName() === 'test');
    const providerAlias = named.getAliasNode()?.getText();
    if (bound.length === 1) {
      const existing = bound[0].getNamedImports().find(item => item.getName() === 'test');
      const existingAlias = existing.getAliasNode()?.getText();
      if ((existingAlias ?? 'test') !== (providerAlias ?? 'test'))
        throw new Error('Test fixture aliases disagree');
    }
    // Edit only the Playwright import span; preserve assertions and the body.
    const scratch = project.createSourceFile('/import.ts', declaration.getText());
    const rewritten = scratch.getImportDeclarations()[0];
    rewritten.getNamedImports().find(item => item.getName() === 'test').remove();
    const remaining = rewritten.getNamedImports().length || rewritten.getDefaultImport()
      || rewritten.getNamespaceImport() ? rewritten.getText() + '\n' : '';
    const fixtureImport = bound.length === 1 ? ''
      : `import { test${providerAlias ? ' as ' + providerAlias : ''} } from ${JSON.stringify(helper_import)};`;
    const replacement = remaining + fixtureImport;
    const result = source.slice(0, declaration.getStart()) + replacement + source.slice(declaration.getEnd());
    process.stdout.write(JSON.stringify({ source: result }));
  } else {
    throw new Error('Ambiguous test fixture provider');
  }
} catch { process.stderr.write('Observation fixture binding rejected'); process.exitCode = 2; }
