/**
 * validators/ast_patcher.js — Surgical AST Locator Patcher
 * Protocol: AGENTS.md Protocol v5 (Deterministic, Enterprise-Grade)
 * 
 * Usage:
 *   node validators/ast_patcher.js <file_path> <old_locator_regex> <new_locator_expr>
 */

import { Project, SyntaxKind } from 'ts-morph';
import fs from 'fs';
import path from 'path';

function patchLocator() {
  const args = process.argv.slice(2);
  if (args.length < 3) {
    console.error('Usage: node validators/ast_patcher.js <target_file> <old_pattern> <new_replacement>');
    process.exit(1);
  }

  const [targetFile, oldPatternStr, newReplacement] = args;
  const absPath = path.resolve(targetFile);

  if (!fs.existsSync(absPath)) {
    console.error(`ERROR: Target file does not exist: ${absPath}`);
    process.exit(1);
  }

  const project = new Project({
    skipAddingFilesFromTsConfig: true,
    compilerOptions: { strict: true, noEmit: true }
  });

  const sourceFile = project.addSourceFileAtPath(absPath);
  const oldPattern = new RegExp(oldPatternStr);
  let replacedCount = 0;

  // Search all CallExpressions (e.g. getByRole, getByTestId, locator)
  sourceFile.forEachDescendant((node) => {
    if (node.isKind(SyntaxKind.CallExpression)) {
      const text = node.getText();
      if (oldPattern.test(text)) {
        let finalReplacement = newReplacement;
        if (text.endsWith('.first()') && !newReplacement.endsWith('.first()')) {
          finalReplacement = `${newReplacement}.first()`;
        }
        node.replaceWithText(finalReplacement);
        replacedCount++;
      }
    }
  });

  if (replacedCount > 0) {
    sourceFile.saveSync();
    console.log(`AST_PATCHER_SUCCESS: Replaced ${replacedCount} occurrence(s) in ${targetFile}`);
    process.exit(0);
  } else {
    console.warn(`AST_PATCHER_NOOP: No matching call expressions found for pattern: ${oldPatternStr}`);
    process.exit(0);
  }
}

patchLocator();
