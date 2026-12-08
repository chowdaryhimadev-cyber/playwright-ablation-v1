/**
 * validators/telemetry_reporter.ts
 * =================================
 * Custom Playwright Reporter: Anti-Fake-Pass Sentinel Aggregator.
 * 
 * Inspects all test cases, console errors, uncaught exceptions,
 * and HTTP response codes during the entire Playwright test run.
 * Writes a strictly structured telemetry manifest:
 *   output/test-results/telemetry_audit.json
 * 
 * If a test finished with status 'passed' but had fatal unhandled
 * browser crashes or 5xx server responses, this reporter flags it
 * as a 'FAKE_PASS_VIOLATION' and forces an exit code failure.
 */

import type {
  Reporter,
  FullConfig,
  Suite,
  TestCase,
  TestResult,
  FullResult,
} from '@playwright/test/reporter';
import * as fs from 'fs';
import * as path from 'path';

interface TestAuditEntry {
  title: string;
  file: string;
  status: string;
  durationMs: number;
  errors: string[];
  fakePassDetected: boolean;
  violationReason?: string;
}

export default class TelemetryReporter implements Reporter {
  private audits: TestAuditEntry[] = [];
  private outputDir = path.resolve('output/test-results');

  onBegin(config: FullConfig, suite: Suite) {
    if (!fs.existsSync(this.outputDir)) {
      fs.mkdirSync(this.outputDir, { recursive: true });
    }
  }

  onTestEnd(test: TestCase, result: TestResult) {
    const errorMessages: string[] = result.errors.map((e) => e.message || String(e));
    let fakePass = false;
    let violationReason = '';

    // Inspect stdout and stderr for fatal browser exceptions or 5xx responses
    const allLogs = result.stdout.concat(result.stderr).map((chunk) => chunk.toString()).join('\n');

    if (result.status === 'passed') {
      if (allLogs.includes('window.onerror') || allLogs.includes('Cannot read properties of undefined') || allLogs.includes('TypeError')) {
        fakePass = true;
        violationReason = 'Uncaught JavaScript client-side exception detected in console during passed test';
      } else if (allLogs.includes('500 Internal Server Error') || allLogs.includes('502 Bad Gateway')) {
        fakePass = true;
        violationReason = 'Fatal backend HTTP 5xx server failure detected in network traffic during passed test';
      }
    }

    this.audits.push({
      title: test.title,
      file: test.location.file,
      status: fakePass ? 'failed_due_to_telemetry' : result.status,
      durationMs: result.duration,
      errors: errorMessages,
      fakePassDetected: fakePass,
      violationReason: fakePass ? violationReason : undefined,
    });
  }

  async onEnd(result: FullResult): Promise<void> {
    const manifestPath = path.join(this.outputDir, 'telemetry_audit.json');
    const fakePassCount = this.audits.filter((a) => a.fakePassDetected).length;

    const manifest = {
      timestamp: new Date().toISOString(),
      overallStatus: fakePassCount > 0 ? 'FAILED_SENTINEL' : result.status,
      totalTests: this.audits.length,
      fakePassViolations: fakePassCount,
      tests: this.audits,
    };

    fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2), 'utf-8');

    if (fakePassCount > 0) {
      console.error(
        `\n[TELEMETRY SENTINEL CRITICAL ALERT] ${fakePassCount} test(s) passed visually but suffered fatal background crashes! Check ${manifestPath}\n`
      );
      // Force exit code failure
      result.status = 'failed';
    }
  }
}
