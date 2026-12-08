/**
 * test_utils/cognitive_assertions.ts
 * ===================================
 * Production-grade TypeScript cognitive assertions for Autonomous QA.
 * Strictly compliant with AST Gatekeeper (validators/ast_validator.js):
 * - Zero XPath/CSS selector dependencies
 * - Type-safe Web-First Expect wrappers
 * - Safe numeric & currency extraction across international formats ($, EUR, GBP, INR)
 * - Real-time Console & Network Sentinel telemetry checks
 */

import { expect, type Page } from '@playwright/test';

export interface TelemetryState {
  consoleErrors: string[];
  unhandledExceptions: string[];
  failedNetworkRequests: { url: string; status: number; statusText: string }[];
}

export class CognitiveAssertions {
  /**
   * Safely extracts a floating-point number from any localized currency or numeric string.
   * Handles:
   *  - $1,234.50 -> 1234.50
   *  - 1.234,50 EUR -> 1234.50
   *  - 49,999.00 -> 49999.00
   *  - Total: 15 items -> 15.00
   */
  static parseCurrency(rawText: string | null | undefined): number {
    if (!rawText || typeof rawText !== 'string') {
      return 0.0;
    }

    let cleaned = rawText.trim();

    // Check if it is a negative amount in accounting format: ($5.00)
    const isNegative = (cleaned.startsWith('(') && cleaned.endsWith(')')) || cleaned.includes('-');

    // European format detection: 1.234,50 (comma is decimal separator)
    if (/,\d{2}$/.test(cleaned) && cleaned.includes('.')) {
      cleaned = cleaned.replace(/\./g, '').replace(',', '.');
    } else {
      // Standard US/UK format: remove thousand commas
      cleaned = cleaned.replace(/,/g, '');
    }

    // Strip everything except digits, decimal point, and negative sign
    const match = cleaned.match(/-?\d+(?:\.\d+)?/);
    if (!match) {
      return 0.0;
    }

    const value = parseFloat(match[0]);
    return isNegative && value > 0 ? -value : value;
  }

  /**
   * Asserts mathematical equality with floating-point tolerance.
   * Prevents fragile 0.1 + 0.2 === 0.30000000000000004 failures.
   */
  static assertMath(
    actual: number,
    expected: number,
    tolerance: number = 0.05,
    description: string = 'Mathematical Invariant Check'
  ): void {
    const diff = Math.abs(actual - expected);
    expect(
      diff <= tolerance,
      `Math Invariant Violation [${description}]: Expected ${expected} (within +/-${tolerance}), but received ${actual}. Diff: ${diff}`
    ).toBe(true);
  }

  /**
   * Asserts that a dynamic tax amount matches the expected tax rate (e.g. 10% = 0.10)
   * based on the subtotal.
   */
  static assertTaxRate(
    subtotal: number,
    taxAmount: number,
    expectedRate: number,
    tolerance: number = 0.05
  ): void {
    const expectedTax = subtotal * expectedRate;
    this.assertMath(
      taxAmount,
      expectedTax,
      tolerance,
      `Tax Rate Verification (${expectedRate * 100}% of ${subtotal})`
    );
  }

  /**
   * Asserts that a grand total equals subtotal + tax + shipping - discounts.
   */
  static assertLedgerTotal(
    grandTotal: number,
    subtotal: number,
    tax: number = 0.0,
    shipping: number = 0.0,
    discount: number = 0.0,
    tolerance: number = 0.05
  ): void {
    const expected = subtotal + tax + shipping - discount;
    this.assertMath(
      grandTotal,
      expected,
      tolerance,
      `Ledger Invariant: Total (${grandTotal}) == Subtotal (${subtotal}) + Tax (${tax}) + Shipping (${shipping}) - Discount (${discount})`
    );
  }

  /**
   * Asserts item count conservation (e.g. cart badge number equals items in table).
   */
  static assertCount(
    actual: number,
    expected: number,
    description: string = 'Quantity Conservation Check'
  ): void {
    expect(
      actual,
      `Count Invariant Violation [${description}]: Expected ${expected} items, but counted ${actual}.`
    ).toBe(expected);
  }

  /**
   * Attaches real-time listeners to intercept console errors, uncaught window exceptions,
   * and failed HTTP 5xx API network responses during test execution.
   */
  static attachTelemetrySentinel(page: Page): TelemetryState {
    const state: TelemetryState = {
      consoleErrors: [],
      unhandledExceptions: [],
      failedNetworkRequests: [],
    };

    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        state.consoleErrors.push(msg.text());
      }
    });

    page.on('pageerror', (exception) => {
      state.unhandledExceptions.push(exception.message || String(exception));
    });

    page.on('response', (response) => {
      const status = response.status();
      if (status >= 500) {
        state.failedNetworkRequests.push({
          url: response.url(),
          status: status,
          statusText: response.statusText(),
        });
      }
    });

    // Real-time CDP Screencast stream for live Dashboard streaming
    try {
      page.context().newCDPSession(page).then(async (client) => {
        await client.send('Page.startScreencast', {
          format: 'jpeg',
          quality: 60,
          everyNthFrame: 1,
        });
        client.on('Page.screencastFrame', async ({ data, sessionId }) => {
          try {
            const fs = await import('fs');
            fs.writeFileSync('output/live_frame.png', Buffer.from(data, 'base64'));
            await client.send('Page.screencastFrameAck', { sessionId });
          } catch (_) {}
        });
      }).catch(() => {});
    } catch (_) {}

    return state;
  }

  /**
   * Evaluates the telemetry sentinel state and hard-fails if uncaught frontend
   * crashes or backend 5xx failures occurred during the test run.
   */
  static assertTelemetryClean(telemetry: TelemetryState, pageLabel: string = 'Active Page'): void {
    if (telemetry.unhandledExceptions.length > 0) {
      throw new Error(
        `[Sentinel Hard Failure] Uncaught JavaScript Exception detected on ${pageLabel}:\n` +
        telemetry.unhandledExceptions.map((err) => `  * ${err}`).join('\n')
      );
    }

    if (telemetry.failedNetworkRequests.length > 0) {
      throw new Error(
        `[Sentinel Hard Failure] Fatal Server 5xx HTTP Error detected during navigation on ${pageLabel}:\n` +
        telemetry.failedNetworkRequests.map((req) => `  * [${req.status}] ${req.url} (${req.statusText})`).join('\n')
      );
    }
  }
}
