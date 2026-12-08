/**
 * test_utils/global_telemetry_fixture.ts
 * ========================================
 * Production-grade Telemetry & Anti-Fake-Pass Fixture.
 * Automatically hooks into every Playwright test execution as an auto fixture.
 * 
 * Intercepts:
 * 1. window.onerror & unhandled client-side JavaScript crashes (pageerror)
 * 2. Unhandled console.error messages from application scripts
 * 3. Fatal HTTP 5xx responses from backend APIs
 * 
 * Strictly asserts at the end of every test that the application
 * did not crash in the background, preventing false-positive passes.
 */

import { test as baseTest, expect } from '@playwright/test';

export interface TelemetryReport {
  uncaughtExceptions: string[];
  consoleErrors: string[];
  serverFailures: { url: string; status: number; statusText: string }[];
}

export const test = baseTest.extend<{ telemetry: TelemetryReport }>({
  telemetry: [
    async ({ page }, use, testInfo) => {
      const report: TelemetryReport = {
        uncaughtExceptions: [],
        consoleErrors: [],
        serverFailures: [],
      };

      // 1. Intercept Uncaught Browser Exceptions (window.onerror)
      page.on('pageerror', (exception) => {
        const msg = exception.message || String(exception);
        report.uncaughtExceptions.push(msg);
      });

      // 2. Intercept Console Errors
      page.on('console', (msg) => {
        if (msg.type() === 'error') {
          const text = msg.text();
          if (!text.includes('favicon.ico') && !text.includes('status of 404')) {
            report.consoleErrors.push(text);
          }
        }
      });

      // 3. Intercept Fatal Backend API 5xx Failures
      page.on('response', (response) => {
        const status = response.status();
        if (status >= 500) {
          report.serverFailures.push({
            url: response.url(),
            status: status,
            statusText: response.statusText(),
          });
        }
      });

      // Yield execution to the test body
      await use(report);

      // After-test assertion: Fail-Closed Sentinel Check
      // Even if Playwright thought the test passed, if the browser crashed or APIs returned 5xx, HARD FAIL!
      if (report.uncaughtExceptions.length > 0) {
        throw new Error(
          `[ANTI-FAKE-PASS SENTINEL] Test appeared to pass visually, but unhandled JavaScript exception(s) crashed the browser:\n` +
          report.uncaughtExceptions.map((err) => `  * ${err}`).join('\n')
        );
      }

      if (report.serverFailures.length > 0) {
        throw new Error(
          `[ANTI-FAKE-PASS SENTINEL] Test appeared to pass, but backend API(s) returned fatal 5xx server errors:\n` +
          report.serverFailures.map((sf) => `  * [${sf.status}] ${sf.url} (${sf.statusText})`).join('\n')
        );
      }
    },
    { auto: true },
  ],
});

export { expect };
