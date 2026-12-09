/** Execution evidence joins actual expect steps to unchanged, reviewed source. */
import type { Reporter, FullConfig, Suite, TestCase, TestResult, FullResult, TestStep, TestError } from '@playwright/test/reporter';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { buildAssertionManifest, type AssertionManifest, type AssertionEntry } from './assertion_manifest.js';
import { inspectSourceClosure, type SourceClosure } from './source_closure.js';

interface ExecutionEntry {
  test_id: string;
  file: string;
  line: number;
  status: string;
  expected_status: string;
  retry: number;
  assertions: Array<{ matcher: string; meaningful: boolean; provenance: string | null; failed: boolean; line: number; column: number }>;
  unmatched_assertions: number;
  source_unchanged: boolean;
  started_at_ms: number;
  completed_at_ms: number;
  observations: Array<Record<string, unknown>>;
  queries: Array<Record<string, unknown>>;
  failed_actions: Array<{ file: string; source_hash: string; line: number; column: number; trace_id: string | null }>;
}

function inside(line: number, column: number, assertion: AssertionEntry): boolean {
  const { start, end } = assertion;
  return (line > start.line || (line === start.line && column >= start.column))
    && (line < end.line || (line === end.line && column <= end.column));
}

export default class EvidenceReporter implements Reporter {
  private manifests = new Map<string, AssertionManifest>();
  private closures = new Map<string, SourceClosure>();
  private entries: ExecutionEntry[] = [];
  private errors = 0;
  private runId = process.env.QA_RUN_ID ?? '';
  private executionId = process.env.QA_EXECUTION_ID ?? null;
  private output = path.resolve(process.env.QA_EVIDENCE_PATH ?? '');
  private runDir = path.resolve(process.env.QA_RUN_DIR ?? '');
  private planned: Array<{ test_id: string; file: string; line: number }> = [];

  onBegin(_config: FullConfig, suite: Suite): void {
    if (!this.runId || !process.env.QA_EVIDENCE_PATH || !process.env.QA_RUN_DIR
        || path.relative(this.runDir, this.output).startsWith('..'))
      throw new Error('Current-run evidence configuration is required');
    fs.mkdirSync(path.dirname(this.output), { recursive: true });
    fs.rmSync(this.output, { force: true });
    const planPath = process.env.QA_SOURCE_PLAN_PATH;
    if (!planPath || path.relative(this.runDir, path.resolve(planPath)).startsWith('..'))
      throw new Error('Pre-launch source plan is required');
    const plan = JSON.parse(fs.readFileSync(planPath, 'utf8')) as {
      run_id: string; source_closures: Record<string, SourceClosure>;
    };
    if (plan.run_id !== this.runId) throw new Error('Source plan run identity mismatch');
    for (const test of suite.allTests()) {
      const file = path.resolve(test.location.file);
      this.planned.push({ test_id: test.id, file, line: test.location.line });
      if (!this.manifests.has(file))
        this.manifests.set(file, buildAssertionManifest(fs.readFileSync(file, 'utf8')));
      if (!this.closures.has(file)) {
        const current = inspectSourceClosure(file);
        if (JSON.stringify(current) !== JSON.stringify(plan.source_closures[file]))
          throw new Error('Source dependencies changed before reporter initialization');
        this.closures.set(file, current);
      }
    }
  }

  onError(_error: TestError): void { this.errors += 1; }

  onTestEnd(test: TestCase, result: TestResult): void {
    const file = path.resolve(test.location.file);
    const manifest = this.manifests.get(file);
    const candidates = manifest?.tests.filter(t => test.location.line >= t.line && test.location.line <= t.end_line) ?? [];
    const declared = candidates.length === 1 ? candidates[0].assertions : [];
    const assertions: ExecutionEntry['assertions'] = [];
    const failedActions: ExecutionEntry['failed_actions'] = [];
    let unmatched = 0;
    // Outer expect.poll steps already attested against the manifest. Playwright emits the internal
    // polling attempts as descendant `expect` steps without a source location, so membership is
    // decided structurally via TestStep.parent rather than by title or line/column strings.
    const attestedPolls = new Set<TestStep>();
    const insideAttestedPoll = (step: TestStep): boolean => {
      for (let ancestor = step.parent; ancestor; ancestor = ancestor.parent)
        if (attestedPolls.has(ancestor)) return true;
      return false;
    };
    const visit = (steps: TestStep[], traceId: string | null = null): void => {
      for (const step of steps) {
        const traced = step.category === 'test.step'
          ? /^qa-action:([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})$/.exec(step.title) : null;
        const currentTrace = traced ? traced[1] : traceId;
        if (step.category === 'expect' && insideAttestedPoll(step)) {
          // Native polling attempts belong to the already-attested outer assertion.
          visit(step.steps, currentTrace);
          continue;
        }
        if (step.category === 'pw:api' && step.error && step.location) {
          const actionFile = path.resolve(step.location.file);
          const sourceHash = this.closures.get(file)?.files[actionFile];
          if (sourceHash) failedActions.push({ file: actionFile, source_hash: sourceHash,
            line: step.location.line, column: step.location.column, trace_id: currentTrace });
        }
        if (step.category === 'expect') {
          const location = step.location;
          const matching = location && path.resolve(location.file) === file
            ? declared.filter(a => inside(location.line, location.column, a)) : [];
          if (matching.length !== 1) unmatched += 1;
          else {
            const assertion = matching[0];
            if (assertion.poll && step.title === `Expect "poll ${assertion.matcher}"`) attestedPolls.add(step);
            assertions.push({ matcher: assertion.matcher,
              meaningful: assertion.meaningful && assertion.awaited,
              provenance: assertion.provenance, failed: Boolean(step.error),
              line: location!.line, column: location!.column });
          }
        }
        visit(step.steps, currentTrace);
      }
    };
    visit(result.steps);
    const hash = crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
    let dependenciesUnchanged = false;
    try {
      dependenciesUnchanged = JSON.stringify(inspectSourceClosure(file)) === JSON.stringify(this.closures.get(file));
    } catch { dependenciesUnchanged = false; }
    const observations: Array<Record<string, unknown>> = [];
    for (const attachment of result.attachments.filter(item => item.name === 'qa-failure-observation')) {
      try {
        if (!attachment.body || attachment.contentType !== 'application/json'
            || attachment.body.length > 132 * 1024) throw new Error('Invalid observation attachment');
        const data = JSON.parse(attachment.body.toString('utf8')) as Record<string, unknown>;
        if (typeof data.capture_module !== 'string' || typeof data.snapshot !== 'string')
          throw new Error('Invalid capture module or snapshot');
        const helper = path.resolve(fileURLToPath(data.capture_module));
        const helperHash = this.closures.get(file)?.files[helper];
        if (!helperHash) throw new Error('Capture helper lacks source attribution');
        const { capture_module: _module, ...payload } = data;
        observations.push({ ...payload, helper_file: helper, helper_hash: helperHash,
          snapshot_hash: crypto.createHash('sha256').update(data.snapshot).digest('hex') });
      } catch { this.errors += 1; }
    }
    const queries: Array<Record<string, unknown>> = [];
    for (const attachment of result.attachments.filter(item => item.name === 'qa-query-evidence')) {
      try {
        if (!attachment.body || attachment.contentType !== 'application/json'
            || attachment.body.length > 16 * 1024) throw new Error('Invalid query attachment');
        const data = JSON.parse(attachment.body.toString('utf8')) as Record<string, unknown>;
        if (typeof data.capture_module !== 'string' || data.run_id !== this.runId
            || data.execution_id !== this.executionId || data.spec_file !== file
            || data.test_id !== test.id || data.retry !== result.retry)
          throw new Error('Query capture identity mismatch');
        const helper = path.resolve(fileURLToPath(data.capture_module));
        const helperHash = this.closures.get(file)?.files[helper];
        if (!helperHash) throw new Error('Query capture helper lacks source attribution');
        const { capture_module: _module, ...payload } = data;
        queries.push({ ...payload, helper_file: helper, helper_hash: helperHash });
      } catch { this.errors += 1; }
    }
    this.entries.push({ test_id: test.id, file, line: test.location.line,
      status: result.status, expected_status: test.expectedStatus, retry: result.retry,
      assertions, unmatched_assertions: unmatched,
      source_unchanged: hash === manifest?.source_hash && dependenciesUnchanged,
      started_at_ms: result.startTime.getTime(), completed_at_ms: Date.now(), observations,
      failed_actions: failedActions, queries });
  }

  onEnd(result: FullResult): void {
    const report = { version: 1, run_id: this.runId, execution_id: this.executionId, runner_status: result.status,
      runner_errors: this.errors, planned: this.planned,
      manifests: Object.fromEntries(this.manifests), source_closures: Object.fromEntries(this.closures), tests: this.entries };
    const staged = `${this.output}.${crypto.randomUUID()}.tmp`;
    fs.writeFileSync(staged, JSON.stringify(report, null, 2), 'utf8');
    fs.renameSync(staged, this.output);
  }
}
