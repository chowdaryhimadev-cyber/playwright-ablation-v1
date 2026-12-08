/** Bounded runtime-source dependency evidence, independent of assertion counting. */
import { Project, SyntaxKind } from 'ts-morph';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { builtinModules } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const hash = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
export function inspectSourceClosure(entry) {
  const packageInfo = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  const packages = new Set(Object.keys({ ...packageInfo.dependencies, ...packageInfo.devDependencies }));
  const files = {};
  const project = new Project({ useInMemoryFileSystem: true });
  let bytesSeen = 0;
  function visit(file) {
    file = path.resolve(file);
    if (files[file]) return;
    if (Object.keys(files).length >= 256) throw new Error('Source closure exceeds file limit');
    const bytes = fs.readFileSync(file);
    bytesSeen += bytes.length;
    if (bytesSeen > 10 * 1024 * 1024) throw new Error('Source closure exceeds byte limit');
    files[file] = hash(bytes);
    if (file.endsWith('.json')) return;
    const source = project.createSourceFile(file, bytes.toString('utf8'), { overwrite: true });
    const modules = [...source.getImportDeclarations().map(n => n.getModuleSpecifierValue()),
      ...source.getExportDeclarations().map(n => n.getModuleSpecifierValue()).filter(Boolean)];
    for (const literal of source.getDescendantsOfKind(SyntaxKind.StringLiteral)) {
      if (literal.getParent()?.getKind() === SyntaxKind.ExternalModuleReference)
        modules.push(literal.getLiteralValue());
    }
    for (const call of source.getDescendantsOfKind(SyntaxKind.CallExpression)) {
      const expression = call.getExpression();
      if (expression.getKind() === SyntaxKind.ImportKeyword || expression.getText() === 'require') {
        const args = call.getArguments();
        if (args.length !== 1 || !args[0].isKind(SyntaxKind.StringLiteral))
          throw new Error('Nonliteral module loading cannot be attributed');
        modules.push(args[0].getLiteralValue());
      }
    }
    for (const module of modules) {
      if (module.startsWith('node:')) continue;
      if (!module.startsWith('.')) {
        if (path.isAbsolute(module) || module.startsWith('file:'))
          throw new Error('Absolute module loading is unsupported');
        const packageName = module.startsWith('@') ? module.split('/').slice(0, 2).join('/') : module.split('/')[0];
        if (!builtinModules.includes(module) && !packages.has(packageName))
          throw new Error('Undeclared package or source alias cannot be attributed');
        continue; // Third-party declarations/versions are bound by package files below.
      }
      const base = path.resolve(path.dirname(file), module);
      const candidates = [base];
      if (/\.(mjs|cjs|js)$/.test(base)) candidates.push(base.replace(/\.mjs$/, '.mts').replace(/\.cjs$/, '.cts').replace(/\.js$/, '.ts'));
      if (!path.extname(base)) candidates.push(...['.ts', '.tsx', '.js', '.jsx', '.mts', '.cts', '.mjs', '.cjs', '.json'].map(ext => base + ext),
        ...['index.ts', 'index.tsx', 'index.js', 'index.mjs'].map(name => path.join(base, name)));
      const resolved = candidates.find(candidate => fs.existsSync(candidate) && fs.statSync(candidate).isFile());
      if (!resolved) throw new Error('Unresolved local source dependency');
      visit(resolved);
    }
  }
  visit(entry);
  for (const name of ['package.json', 'package-lock.json']) {
    const file = path.join(root, name);
    if (fs.existsSync(file)) visit(file);
  }
  return { files };
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try { process.stdout.write(JSON.stringify(inspectSourceClosure(process.argv[2]))); }
  catch { process.stderr.write('Source closure inspection failed'); process.exitCode = 2; }
}
