// Construct exactly one name-literal edit at an attributed UTF-16 source span.
import fs from 'node:fs';
import crypto from 'node:crypto';
import { Project, SyntaxKind } from 'ts-morph';
try {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const bytes = fs.readFileSync(input.file);
  if (crypto.createHash('sha256').update(bytes).digest('hex') !== input.hash)
    throw new Error('Changed source');
  const text = bytes.toString('utf8');
  const project = new Project({ useInMemoryFileSystem: true });
  const source = project.createSourceFile('/candidate.ts', text);
  const calls = source.getDescendantsOfKind(SyntaxKind.CallExpression).filter(call =>
    call.getStart() === input.start && call.getEnd() === input.end && call.getText() === input.locator);
  if (calls.length !== 1) throw new Error('Ambiguous source span');
  const call = calls[0], expression = call.getExpression(), args = call.getArguments();
  if (!expression.isKind(SyntaxKind.PropertyAccessExpression) || expression.getName() !== 'getByRole'
      || args.length !== 2 || !args[0].isKind(SyntaxKind.StringLiteral)
      || args[0].getLiteralValue() !== input.role || !args[1].isKind(SyntaxKind.ObjectLiteralExpression))
    throw new Error('Unsupported locator');
  const names = args[1].getProperties().filter(property =>
    property.isKind(SyntaxKind.PropertyAssignment) && property.getName() === 'name');
  const value = names.length === 1 ? names[0].getInitializer() : null;
  if (!value?.isKind(SyntaxKind.StringLiteral) || value.getLiteralValue() !== input.old_name
      || typeof input.name !== 'string' || !input.name || input.name === input.old_name)
    throw new Error('Unsupported name replacement');
  const candidate = text.slice(0, value.getStart()) + JSON.stringify(input.name) + text.slice(value.getEnd());
  process.stdout.write(JSON.stringify({ candidate }));
} catch { process.stderr.write('Observed name edit unavailable'); process.exitCode = 2; }
