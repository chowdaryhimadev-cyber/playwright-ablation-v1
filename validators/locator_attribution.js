/** Resolve a public failed API source location to an unchanged imported POM locator. */
import { Project, SyntaxKind } from 'ts-morph';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { markerShape } from './query_binding.js';

const actions = new Set(['click', 'dblclick', 'fill', 'check', 'uncheck', 'setChecked',
  'selectOption', 'press', 'hover', 'dragTo']);

try {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const unsupported = () => process.stdout.write(JSON.stringify({ status: 'UNSUPPORTED' }));
  const managedRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
  const nativeTypes = path.resolve(managedRoot, 'node_modules/playwright-core/types/types.d.ts');
  const nativeHash = fs.existsSync(nativeTypes)
    ? crypto.createHash('sha256').update(fs.readFileSync(nativeTypes)).digest('hex') : null;
  const queryHelper = path.resolve(managedRoot, 'test_utils/query_evidence.ts');
  const queryHash = crypto.createHash('sha256').update(fs.readFileSync(queryHelper)).digest('hex');
  const project = new Project({ skipAddingFilesFromTsConfig: true,
    compilerOptions: { target: 99, strict: true, baseUrl: managedRoot,
      paths: { '@playwright/test': ['node_modules/@playwright/test/index.d.ts'] } } });
  for (const [name, expected] of Object.entries(input.sources)) {
    const bytes = fs.readFileSync(name);
    if (crypto.createHash('sha256').update(bytes).digest('hex') !== expected)
      throw new Error('Source changed');
    if (/\.[cm]?[jt]sx?$/.test(name)) project.addSourceFileAtPath(name);
  }
  function reviewedFunction(expression, name) {
    if (!expression.isKind(SyntaxKind.Identifier) || expression.getText() !== name) return null;
    const symbol = expression.getSymbol();
    const declarations = (symbol?.getAliasedSymbol() ?? symbol)?.getDeclarations() ?? [];
    if (declarations.length !== 1 || !declarations[0].isKind(SyntaxKind.FunctionDeclaration)
        || declarations[0].getName() !== name) return null;
    const file = path.resolve(declarations[0].getSourceFile().getFilePath());
    return input.sources[file] === queryHash ? { file, source_hash: queryHash } : null;
  }
  function delegation(call) {
    const wrappers = [], seen = new Set();
    for (let depth = 0; depth < 5; depth++) {
      const expression = call.getExpression();
      if (!expression.isKind(SyntaxKind.PropertyAccessExpression) || expression.getName() !== 'getByRole') return null;
      const declarations = expression.getSymbol()?.getDeclarations() ?? [];
      if (declarations.length !== 1) return null;
      const declaration = declarations[0];
      const file = path.resolve(declaration.getSourceFile().getFilePath());
      if (file === nativeTypes && declaration.isKind(SyntaxKind.MethodSignature)) {
        const owner = declaration.getParent();
        if (!owner.isKind(SyntaxKind.InterfaceDeclaration) || !['Page', 'Locator'].includes(owner.getName())) return null;
        if (crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex') !== nativeHash)
          throw new Error('Native declaration changed during inspection');
        return { status: 'STATIC_IDENTITY_FORWARDING', runtime_binding: 'UNVERIFIED',
          terminal_receiver: expression.getExpression().getText(), native_interface: owner.getName(),
          native_declaration_file: file,
          native_declaration_hash: nativeHash, wrappers };
      }
      if (!input.sources[file] || !declaration.isKind(SyntaxKind.MethodDeclaration)
          || declaration.isStatic() || declaration.getDecorators().length || seen.has(declaration)) return null;
      seen.add(declaration);
      const params = declaration.getParameters(), statements = declaration.getBody()?.getStatements() ?? [];
      if (params.length !== 2 || params.some(param => !param.getNameNode().isKind(SyntaxKind.Identifier)
          || param.getDecorators().length)
          || statements.length !== 1 || !statements[0].isKind(SyntaxKind.ReturnStatement)) return null;
      const next = statements[0].getExpression();
      if (next?.isKind(SyntaxKind.CallExpression)) {
        const bridge = reviewedFunction(next.getExpression(), 'captureScopedRole'), args = next.getArguments();
        if (bridge && args.length === 4 && args[0].getText() === 'this.page' && args[1].getText() === 'this.root'
            && args.slice(2).every((arg, index) => arg.isKind(SyntaxKind.Identifier)
              && arg.getSymbol()?.getDeclarations()[0] === params[index])) {
          if (wrappers.length >= 4) return null;
          const native = args[1].getType().getProperty('getByRole')?.getDeclarations() ?? [];
          if (native.length !== 1 || path.resolve(native[0].getSourceFile().getFilePath()) !== nativeTypes
              || native[0].getParent()?.getName?.() !== 'Locator') return null;
          wrappers.push({ file, source_hash: input.sources[file], start: declaration.getStart(), end: declaration.getEnd() });
          return { status: 'STATIC_REVIEWED_QUERY_BRIDGE', runtime_binding: 'UNVERIFIED',
            terminal_receiver: 'this.root', native_interface: 'Locator',
            native_declaration_file: nativeTypes, native_declaration_hash: nativeHash, wrappers, bridge };
        }
      }
      if (!next?.isKind(SyntaxKind.CallExpression) || next.getArguments().length !== 2
          || next.getArguments().some((arg, index) => !arg.isKind(SyntaxKind.Identifier)
            || arg.getSymbol()?.getDeclarations()[0] !== params[index])) return null;
      wrappers.push({ file, source_hash: input.sources[file], start: declaration.getStart(), end: declaration.getEnd() });
      call = next;
    }
    return null;
  }
  const source = project.getSourceFile(path.resolve(input.file));
  if (!source || !Number.isInteger(input.line) || !Number.isInteger(input.column)
      || input.line < 1 || input.column < 1) throw new Error('Invalid action location');
  const lines = source.getFullText().split('\n');
  if (input.line > lines.length || input.column > lines[input.line - 1].length + 1)
    throw new Error('Action location outside source');
  let position = input.column - 1;
  for (let index = 0; index < input.line - 1; index++) position += lines[index].length + 1;
  function actionShape(call) {
    const expression = call.getExpression();
    if (expression.isKind(SyntaxKind.PropertyAccessExpression) && actions.has(expression.getName()))
      return { method: expression.getName(), receiver: expression.getExpression() };
    if (!expression.isKind(SyntaxKind.CallExpression)
        || !(reviewedFunction(expression.getExpression(), 'prepareObservedAction')
             || reviewedFunction(expression.getExpression(), 'prepareTracedAction'))) return null;
    const args = expression.getArguments();
    if (args.length !== 2 || !args[1].isKind(SyntaxKind.StringLiteral)
        || !actions.has(args[1].getLiteralValue()) || call.hasQuestionDotToken()
        || expression.hasQuestionDotToken()) return null;
    return { method: args[1].getLiteralValue(), receiver: args[0] };
  }
  const calls = source.getDescendantsOfKind(SyntaxKind.CallExpression).filter(call => {
    if (!actionShape(call)) return false;
    const enclosing = call.getParent()?.isKind(SyntaxKind.AwaitExpression) ? call.getParent() : call;
    return enclosing.getStart() <= position && position <= enclosing.getEnd();
  });
  if (calls.length !== 1) { unsupported(); }
  else {
    const action = actionShape(calls[0]);
    let receiver = action.receiver;
    const visited = new Set();
    for (let depth = 0; depth < 4; depth++) {
      const declarations = receiver.getSymbol()?.getDeclarations() ?? [];
      if (declarations.length !== 1 || !declarations[0].isKind(SyntaxKind.VariableDeclaration)) break;
      const declaration = declarations[0];
      if (visited.has(declaration) || !declaration.getInitializer()
          || declaration.getVariableStatement()?.getDeclarationKind() !== 'const') break;
      visited.add(declaration);
      receiver = declaration.getInitializer();
    }
    const declarations = receiver.getSymbol()?.getDeclarations() ?? [];
    let locator = receiver.isKind(SyntaxKind.CallExpression) ? receiver : null;
    if (!locator && declarations.length === 1) {
      const declaration = declarations[0];
      if (declaration.isKind(SyntaxKind.GetAccessor)) {
        const statements = declaration.getBody()?.getStatements() ?? [];
        if (statements.length === 1 && statements[0].isKind(SyntaxKind.ReturnStatement))
          locator = statements[0].getExpression();
      } else if (declaration.isKind(SyntaxKind.PropertyDeclaration) && declaration.isReadonly())
        locator = declaration.getInitializer();
    }
    let instrumentation = null;
    if (locator?.isKind(SyntaxKind.CallExpression) && locator.getExpression().getText() === 'withObservedQuery') {
      const marker = markerShape(locator), helper = reviewedFunction(locator.getExpression(), 'withObservedQuery');
      const all = locator.getSourceFile().getDescendantsOfKind(SyntaxKind.CallExpression)
        .filter(item => item.getExpression().getText() === 'withObservedQuery');
      if (marker && helper && all.every(item => markerShape(item))
          && all.filter(item => markerShape(item).id === marker.id).length === 1) {
        instrumentation = { id: marker.id, helper_file: helper.file, helper_hash: helper.source_hash };
        locator = marker.locator;
      }
    }
    if (!locator?.isKind(SyntaxKind.CallExpression)) { unsupported(); }
    else {
      const expression = locator.getExpression();
      const args = locator.getArguments();
      let role = null, name = null;
      const optionNames = new Set();
      const options = {};
      const staticOptions = args[1]?.isKind(SyntaxKind.ObjectLiteralExpression)
        && args[1].getProperties().every(property => {
          if (!property.isKind(SyntaxKind.PropertyAssignment)
              || property.getNameNode().isKind(SyntaxKind.ComputedPropertyName)
              || optionNames.has(property.getName())) return false;
          optionNames.add(property.getName());
          const value = property.getInitializer();
          if (!value || ![SyntaxKind.StringLiteral, SyntaxKind.TrueKeyword,
            SyntaxKind.FalseKeyword, SyntaxKind.NumericLiteral].includes(value.getKind())) return false;
          options[property.getName()] = value.isKind(SyntaxKind.TrueKeyword) ? true
            : value.isKind(SyntaxKind.FalseKeyword) ? false : value.getLiteralValue();
          return true;
        });
      if (expression.isKind(SyntaxKind.PropertyAccessExpression) && expression.getName() === 'getByRole'
          && args.length === 2 && args[0].isKind(SyntaxKind.StringLiteral)
          && staticOptions) {
        role = args[0].getLiteralValue();
        const named = args[1].getProperty('name');
        if (named?.isKind(SyntaxKind.PropertyAssignment)
            && named.getInitializer()?.isKind(SyntaxKind.StringLiteral))
          name = named.getInitializer().getLiteralValue();
      }
      const target = path.resolve(locator.getSourceFile().getFilePath());
      if (!role || !name || !input.sources[target] || target === path.resolve(input.spec)) { unsupported(); }
      else process.stdout.write(JSON.stringify({ status: 'ATTRIBUTED', target_file: target,
        target_hash: input.sources[target], start: locator.getStart(), end: locator.getEnd(),
        offset_unit: 'UTF16_CODE_UNIT', locator_text: locator.getText(), role, name, action: action.method,
        delegation: delegation(locator), instrumentation, options }));
    }
  }
} catch { process.stderr.write('Locator source attribution unavailable'); process.exitCode = 2; }
