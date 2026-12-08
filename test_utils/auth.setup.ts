/**
 * agents/auth_agent.ts
 * ====================
 * Dynamic Auth Agent — works on ANY website.
 *
 * Strategy:
 * 1. Navigate to the target URL
 * 2. Scan the live DOM Accessibility Tree for auth triggers (login buttons/links)
 * 3. Click the trigger and wait for the login form to appear
 * 4. Dynamically locate email + password fields from the live DOM (no hardcoded selectors)
 * 5. Type credentials with human-like delays using stealth browser
 * 6. Wait for post-auth URL change and save storage state
 */

import { test as setup } from '@playwright/test';
import { chromium } from 'playwright-extra';
import stealth from 'puppeteer-extra-plugin-stealth';
import * as fs from 'fs';
import * as path from 'path';

chromium.use(stealth());

const BASE_URL  = process.env.BASE_URL  || 'http://localhost:3000';

const getDomainSlug = (urlStr: string): string => {
  try {
    const parsed = new URL(urlStr);
    return (parsed.hostname || 'default').replace(/[^a-zA-Z0-9]/g, '_');
  } catch {
    return 'default';
  }
};

const authFile = process.env.AUTH_STATE_PATH || `playwright/.auth/${getDomainSlug(BASE_URL)}.json`;
const EMAIL     = process.env.TEST_EMAIL    || '';
const PASSWORD  = process.env.TEST_PASSWORD || '';
const useAuth   = process.env.NO_AUTH !== '1' && process.env.USE_AUTH !== '0';

if (useAuth && (!EMAIL || !PASSWORD)) {
  throw new Error('[AuthAgent] TEST_EMAIL and TEST_PASSWORD must be set in .env');
}

/** Broad patterns that semantically mean "open login form" on any site */
const AUTH_TRIGGER_PATTERNS = [
  'button:has-text("Log in")',
  'button:has-text("Login")',
  'button:has-text("Sign in")',
  'button:has-text("Sign In")',
  'a:has-text("Log in")',
  'a:has-text("Login")',
  'a:has-text("Sign in")',
  '[href*="login"]',
  '[href*="signin"]',
  '[data-testid*="login"]',
  '[data-testid*="signin"]',
];

/** Broad patterns that match email/username fields on any site */
const EMAIL_FIELD_PATTERNS = [
  'input[type="email"]',
  'input[name="email"]',
  'input[name="username"]',
  'input[name="identifier"]',
  'input[name="user"]',
  'input[autocomplete="email"]',
  'input[autocomplete="username"]',
  'input[placeholder*="email" i]',
  'input[placeholder*="user" i]',
  '[data-testid*="email"] input',
  '[data-testid*="username"] input',
  '.cl-formFieldInput[name="identifier"]',  // Clerk
  
  '#username',
];

/** Broad patterns that match password fields on any site */
const PASSWORD_FIELD_PATTERNS = [
  'input[type="password"]',
  'input[name="password"]',
  'input[autocomplete="current-password"]',
  'input[placeholder*="password" i]',
  '[data-testid*="password"] input',
];

/** Find first visible element matching any of the given selector patterns */
async function findFirst(page: any, patterns: string[]): Promise<any | null> {
  for (const pattern of patterns) {
    try {
      const loc = page.locator(pattern).first();
      if (await loc.isVisible({ timeout: 2000 })) return loc;
    } catch (_) {}
  }
  return null;
}

setup('authenticate', async () => {
  setup.setTimeout(60000);
  console.log(`[AuthAgent] Launching stealth browser for ${BASE_URL}`);
  const browser = await chromium.launch({ headless: false });
  const context = await browser.newContext();
  const page    = await context.newPage();

  console.log(`[AuthAgent] Navigating to ${BASE_URL}`);
  await page.goto(BASE_URL, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(2000);

  // --- Step 1: Dismiss any blocking overlay (cookie banners, promos) ---
  const DISMISS_PATTERNS = [
    
    'button:has-text("Accept")',
    'button:has-text("Close")',
    'button:has-text("Dismiss")',
    '[aria-label="Close"]',
    '[data-testid="modal-close"]',
  ];
  for (const p of DISMISS_PATTERNS) {
    try {
      const btn = page.locator(p).first();
      if (await btn.isVisible({ timeout: 1500 })) {
        console.log(`[AuthAgent] Dismissing overlay: ${p}`);
        await btn.click({ delay: 80 });
        await page.waitForTimeout(800);
        break;
      }
    } catch (_) {}
  }

  // --- Step 2: Find and click the auth trigger ---
  let emailField = await findFirst(page, EMAIL_FIELD_PATTERNS);

  if (!emailField) {
    console.log('[AuthAgent] No email field on landing page — looking for auth trigger...');
    const trigger = await findFirst(page, AUTH_TRIGGER_PATTERNS);
    if (trigger) {
      console.log('[AuthAgent] Found auth trigger, dismissing any blocking modals first...');
      try {
        await page.keyboard.press('Escape').catch(() => {});
        const dismissBtn = page.getByRole('button', { name: /got it|close|dismiss|agree|accept|thanks/i }).first();
        if (await dismissBtn.isVisible({ timeout: 400 }).catch(() => false)) {
          await dismissBtn.click({ force: true }).catch(() => {});
          await page.waitForTimeout(300);
        }
      } catch (_) {}

      console.log('[AuthAgent] Clicking auth trigger...');
      try {
        await trigger.click({ delay: 120, timeout: 5000 });
      } catch (_) {
        await page.keyboard.press('Escape').catch(() => {});
        await trigger.click({ force: true, timeout: 5000 }).catch(() => {});
      }
      await page.waitForTimeout(1500);
    } else {
      // Try navigating to common login paths
      for (const loginPath of ['/login', '/signin', '/auth/login', '/auth/signin']) {
        console.log(`[AuthAgent] Trying direct navigation to ${loginPath}`);
        await page.goto(BASE_URL.replace(/\/$/, '') + loginPath, { waitUntil: 'networkidle' });
        emailField = await findFirst(page, EMAIL_FIELD_PATTERNS);
        if (emailField) break;
      }
    }
    emailField = await findFirst(page, EMAIL_FIELD_PATTERNS);
  }

  if (!emailField) {
    throw new Error('[AuthAgent] Could not find email/username field on any auth page. Check credentials or add site-specific selector.');
  }

  // --- Step 3: Fill credentials with human-like typing ---
  console.log('[AuthAgent] Typing email...');
  await emailField.click();
  await emailField.pressSequentially(EMAIL, { delay: 100 + Math.random() * 40 });

  // Some sites (Clerk, Auth0) use a multi-step form — press Enter to advance
  await emailField.press('Enter');
  await page.waitForTimeout(1200);

  const passwordField = await findFirst(page, PASSWORD_FIELD_PATTERNS);
  if (!passwordField) {
    throw new Error('[AuthAgent] Could not find password field. Site may use SSO/OTP or a multi-step flow.');
  }

  console.log('[AuthAgent] Typing password...');
  await passwordField.click();
  await passwordField.pressSequentially(PASSWORD, { delay: 90 + Math.random() * 35 });

  // --- Step 4: Submit ---
  const SUBMIT_PATTERNS = [
    'button[type="submit"]',
    'button:has-text("Log in")',
    'button:has-text("Login")',
    'button:has-text("Sign in")',
    'button:has-text("Continue")',
    'input[type="submit"]',
  ];
  const submitBtn = await findFirst(page, SUBMIT_PATTERNS);
  if (submitBtn) {
    console.log('[AuthAgent] Clicking submit...');
    await submitBtn.click({ delay: 150 });
  } else {
    await passwordField.press('Enter');
  }

  // --- Step 5: Wait for authenticated state ---
  console.log('[AuthAgent] Waiting for authenticated redirect...');
  try {
    await page.waitForURL(
      url => !url.toString().includes('/login') &&
             !url.toString().includes('/signin') &&
             !url.toString().includes('/auth'),
      { timeout: 20000 }
    );
    console.log(`[AuthAgent] Authenticated. Current URL: ${page.url()}`);
  } catch {
    console.warn('[AuthAgent] URL did not change from auth page within 20s. Saving state anyway.');
  }

  await page.waitForTimeout(3000);

  // --- Step 6: Jedi Mind Trick (Inject Anti-Popup Cookies) ---
  console.log('[AuthAgent] Injecting universal cookie consent bypass (Jedi Mind Trick)...');
  const domain = new URL(BASE_URL).hostname;
  await context.addCookies([
    { name: 'cookie_consent', value: 'accepted', domain: domain, path: '/' },
    { name: 'cookie_notice_accepted', value: 'true', domain: domain, path: '/' },
    { name: 'OptanonAlertBoxClosed', value: new Date().toISOString(), domain: domain, path: '/' }, // OneTrust bypass
    { name: 'CONSENT', value: 'YES+', domain: domain, path: '/' } // Google/Generic bypass
  ]);

  // --- Step 7: Save session ---
  fs.mkdirSync(path.dirname(authFile), { recursive: true });
  await context.storageState({ path: authFile });
  console.log(`[AuthAgent] Session saved to ${authFile}`);

  await browser.close();
});
