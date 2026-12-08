/**
 * test_utils/controller_actions.ts
 * =================================
 * Enterprise Controller Actions Harness (TypeScript / Playwright Fixture).
 * Enables tests to perform out-of-band actions like 2FA TOTP generation,
 * API verification, and OTP parsing without UI blocking.
 */

import { test as baseTest, APIRequestContext } from '@playwright/test';
import crypto from 'crypto';

export class ControllerActions {
  private request: APIRequestContext;

  constructor(request: APIRequestContext) {
    this.request = request;
  }

  /**
   * Generates a standard RFC 6238 6-digit TOTP token from a base32 seed key.
   */
  public getTotpCode(secretSeed: string, timeStepSeconds: number = 30): string {
    const cleanedSeed = secretSeed.replace(/[\s-]+/g, '').toUpperCase();
    const base32chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
    let bits = '';

    for (let i = 0; i < cleanedSeed.length; i++) {
      const val = base32chars.indexOf(cleanedSeed.charAt(i));
      if (val === -1) continue;
      bits += val.toString(2).padStart(5, '0');
    }

    const bytes = [];
    for (let i = 0; i + 8 <= bits.length; i += 8) {
      bytes.push(parseInt(bits.substr(i, 8), 2));
    }
    const key = Buffer.from(bytes);

    const epoch = Math.floor(Date.now() / 1000);
    const counter = Math.floor(epoch / timeStepSeconds);
    const counterBuffer = Buffer.alloc(8);
    counterBuffer.writeBigInt64BE(BigInt(counter), 0);

    const hmac = crypto.createHmac('sha1', key);
    hmac.update(counterBuffer);
    const digest = hmac.digest();

    const offset = digest[digest.length - 1] & 0xf;
    const code =
      ((digest[offset] & 0x7f) << 24) |
      ((digest[offset + 1] & 0xff) << 16) |
      ((digest[offset + 2] & 0xff) << 8) |
      (digest[offset + 3] & 0xff);

    const otp = (code % 1000000).toString().padStart(6, '0');
    return otp;
  }

  /**
   * Parses an OTP code from a notification, email, or webhook text message.
   */
  public extractOtpFromText(text: string): string | null {
    if (!text) return null;
    const match = text.match(/(?:code|otp|pin)\s*(?:is|:)?\s*([0-9]{4,8})/i) || text.match(/\b([0-9]{6})\b/);
    return match ? match[1] : null;
  }

  /**
   * Performs an out-of-band HTTP API request to assert backend database/service state.
   */
  public async queryApi(url: string, options?: { method?: string; data?: unknown; headers?: Record<string, string> }): Promise<unknown> {
    const method = options?.method?.toUpperCase() || 'GET';
    const response = await this.request.fetch(url, {
      method: method,
      data: options?.data,
      headers: options?.headers,
    });
    return await response.json().catch(() => ({ status: response.status() }));
  }
}

export const test = baseTest.extend<{ actions: ControllerActions }>({
  actions: async ({ request }, use) => {
    const actionsInstance = new ControllerActions(request);
    await use(actionsInstance);
  },
});
