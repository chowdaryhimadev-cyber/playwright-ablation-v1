import { defineConfig, devices } from '@playwright/test';
import { resolve } from 'path';
import * as fs from 'fs';
import * as dotenv from 'dotenv';

// Always load .env so test credentials and configuration are populated
dotenv.config();

const isCI = !!process.env.CI;
const runOutput = process.env.QA_WORKSPACE_OUTPUT || 'output';

const getDomainSlug = (urlStr: string): string => {
  try {
    const parsed = new URL(urlStr);
    return (parsed.hostname || 'default').replace(/[^a-zA-Z0-9]/g, '_');
  } catch {
    return 'default';
  }
};

const useAuth = process.env.NO_AUTH !== '1' && process.env.USE_AUTH !== '0';
const configuredBaseUrl = process.env.PLAYWRIGHT_BASE_URL || process.env.BASE_URL || 'http://localhost:3000';
const explicitAuthFile = process.env.QA_STORAGE_STATE || process.env.PLAYWRIGHT_STORAGE_STATE || process.env.AUTH_STATE_PATH;
let candidateAuthFile = explicitAuthFile || resolve(`playwright/.auth/${getDomainSlug(configuredBaseUrl)}.json`);
if (!explicitAuthFile && !fs.existsSync(candidateAuthFile)) {
  const slug = getDomainSlug(configuredBaseUrl);
  const altSlug = slug.startsWith('www_') ? slug.slice(4) : `www_${slug}`;
  const altFile = resolve(`playwright/.auth/${altSlug}.json`);
  if (fs.existsSync(altFile)) {
    candidateAuthFile = altFile;
  }
}
const resolvedStorageState = (process.env.QA_STORAGE_STATE && fs.existsSync(process.env.QA_STORAGE_STATE))
  ? process.env.QA_STORAGE_STATE
  : ((useAuth && fs.existsSync(candidateAuthFile)) ? candidateAuthFile : undefined);

let parsedExtraHttpHeaders: Record<string, string> | undefined = undefined;
if (process.env.EXTRA_HTTP_HEADERS) {
  try {
    const rawHeaders = JSON.parse(process.env.EXTRA_HTTP_HEADERS);
    if (rawHeaders && typeof rawHeaders === 'object' && !Array.isArray(rawHeaders)) {
      const normalized: Record<string, string> = {};
      for (const [k, v] of Object.entries(rawHeaders)) {
        if (typeof k === 'string' && typeof v === 'string') {
          normalized[k] = v;
        }
      }
      if (Object.keys(normalized).length > 0) {
        parsedExtraHttpHeaders = normalized;
      }
    }
  } catch {
    // Ignore malformed EXTRA_HTTP_HEADERS JSON
  }
}

const isHeaded = 
  process.env.HEADED === '1' || 
  process.env.PLAYWRIGHT_HEADED === '1' || 
  process.argv.some(arg => arg.includes('--headed') || arg.includes('--debug') || arg.includes('--ui'));

const cloudWsEndpoint = 
  process.env.PLAYWRIGHT_SERVICE_URL || 
  process.env.BROWSERSTACK_WS_ENDPOINT || 
  process.env.LAMBDATEST_WS_ENDPOINT;

const isCrossBrowser = 
  process.env.CROSS_BROWSER === '1' || 
  process.env.ALL_BROWSERS === '1' ||
  process.argv.some(arg => arg.includes('firefox') || arg.includes('webkit') || arg.includes('all-browsers'));

export default defineConfig({
  testDir: resolve(runOutput, 'tests'),
  timeout: 60000,
  retries: isCI ? 2 : 0,
  repeatEach: 1,
  workers: isHeaded ? 1 : (isCI ? 4 : (process.env.PLAYWRIGHT_WORKERS ? parseInt(process.env.PLAYWRIGHT_WORKERS) : 2)),
  fullyParallel: !isHeaded,

  reporter: [
    ['html', { outputFolder: resolve(runOutput, 'playwright-report'), open: 'never' }],
    ['json', { outputFile: process.env.PLAYWRIGHT_JSON_OUTPUT_NAME || 'output/test-results/results.json' }],
    ['junit', { outputFile: resolve(runOutput, 'test-results/results.xml') }],
    ['./validators/telemetry_reporter.ts'],
    ['line'],
  ],

  outputDir: resolve(runOutput, 'test-results'),
  snapshotDir: resolve(runOutput, 'visual-baselines'),
  updateSnapshots: process.env.UPDATE_SNAPSHOTS === 'true' ? 'all' : 'none',

  expect: {
    timeout: 10000,
    toHaveScreenshot: {
      maxDiffPixelRatio: 0.02,
      threshold: 0.3,
      animations: 'disabled',
    },
  },


  use: {
    baseURL: configuredBaseUrl,
    ...(resolvedStorageState ? { storageState: resolvedStorageState } : {}),
    ...(parsedExtraHttpHeaders ? { extraHTTPHeaders: parsedExtraHttpHeaders } : {}),
    actionTimeout: 25000,
    navigationTimeout: 45000,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: {
      mode: 'retain-on-failure',
      size: { width: 1280, height: 720 },
    },
    headless: !isHeaded,
    viewport: isHeaded ? null : { width: 1280, height: 720 },
    ...(isHeaded ? {} : { deviceScaleFactor: 1 }),
    testIdAttribute: process.env.PLAYWRIGHT_TEST_ID_ATTRIBUTE || 'data-testid',
    ...(cloudWsEndpoint ? { connectOptions: { wsEndpoint: cloudWsEndpoint } } : {}),
    launchOptions: {
      args: [
        ...(isHeaded ? ['--start-maximized'] : ['--window-size=1280,720', '--force-device-scale-factor=1']),
        '--disable-background-timer-throttling',
        '--disable-backgrounding-occluded-windows',
        '--disable-renderer-backgrounding',
        '--no-default-browser-check',
        ...(process.env.QA_BLOCK_AD_HOSTS !== '0'
          ? ['--host-resolver-rules=MAP *googlesyndication.com 127.0.0.1, MAP *doubleclick.net 127.0.0.1, MAP *googleadservices.com 127.0.0.1, MAP *adservice.google.com 127.0.0.1, MAP *adtrafficquality.google 127.0.0.1']
          : []),
      ],
      slowMo: isHeaded ? 800 : 0,
    },
  },

  projects: [
    ...(useAuth && !resolvedStorageState ? [{
      name: 'setup',
      testDir: './test_utils',
      testMatch: 'auth.setup.ts',
    }] : []),
    {
      name: 'chromium',
      ...(useAuth && !resolvedStorageState ? { dependencies: ['setup'] } : {}),
      use: {
        ...devices['Desktop Chrome'],
        ...(resolvedStorageState ? { storageState: resolvedStorageState } : {}),
      },
    },
    ...(isCrossBrowser ? [
      {
        name: 'firefox',
        ...(useAuth && !resolvedStorageState ? { dependencies: ['setup'] } : {}),
        use: {
          ...devices['Desktop Firefox'],
          ...(resolvedStorageState ? { storageState: resolvedStorageState } : {}),
        },
      },
      {
        name: 'webkit',
        ...(useAuth && !resolvedStorageState ? { dependencies: ['setup'] } : {}),
        use: {
          ...devices['Desktop Safari'],
          ...(resolvedStorageState ? { storageState: resolvedStorageState } : {}),
        },
      },
    ] : []),
  ],
});

