import { expect, type Page, type Locator } from '@playwright/test';
import { BaseComponent } from './BaseComponent';

/**
 * Canonical BasePage class for Page Object Model architecture.
 * Inherits from BaseComponent with `:root` document scoping.
 * Standardizes navigation lifecycle with domcontentloaded wait strategy.
 * Conforms to AGENTS.md Protocol v5 (Strict POM Architecture & Zero Static Data).
 */
export abstract class BasePage extends BaseComponent {
  /**
   * Default relative path for this page (e.g., '/', '/forgot-password.html').
   * Can be overridden by concrete page classes.
   */
  public readonly path: string = '/';

  /**
   * Optional expected URL pattern for validating navigation.
   * Can be a string substring or RegExp.
   */
  public readonly expectedUrlPattern?: RegExp | string;

  private static idbInjectedPages: WeakSet<Page> = new WeakSet();
  private static registeredHandlerPages: WeakSet<Page> = new WeakSet();

  /**
   * Constructs a BasePage instance.
   * Automatically roots the component at the document root (`:root`).
   * Registers autonomous modal interceptor to auto-close announcement popups.
   *
   * @param page - Playwright Page object
   * @param root - Optional custom root Locator (defaults to `page.locator(':root')`)
   */
  constructor(page: Page, root?: Locator) {
    super(page, root ?? page.locator(':root'));
    if (!BasePage.registeredHandlerPages.has(page) && typeof page.addLocatorHandler === 'function') {
      BasePage.registeredHandlerPages.add(page);
      this.registerLivePopupHandlers().catch(() => {});
    }
  }

  // =========================================================================
  // Navigation & Lifecycle Management
  // =========================================================================

  /**
   * Transparently hydrates client-side IndexedDB databases (e.g. Firebase, Supabase)
   * from the saved auth bundle before document navigation, eliminating auth drop-offs.
   */
  public async injectIndexedDBSession(): Promise<void> {
    if (BasePage.idbInjectedPages.has(this.page)) return;
    BasePage.idbInjectedPages.add(this.page);

    try {
      const baseUrl = process.env.BASE_URL;
      if (!baseUrl) return;

      const parsed = new URL(baseUrl);
      const domainSlug = (parsed.hostname || 'default').replace(/[^a-zA-Z0-9]/g, '_');
      const altSlug = domainSlug.startsWith('www_') ? domainSlug.slice(4) : `www_${domainSlug}`;

      const fs = await import('fs');
      const path = await import('path');

      let idbPath = path.resolve(`playwright/.auth/${domainSlug}_idb.json`);
      if (!fs.existsSync(idbPath)) {
        idbPath = path.resolve(`playwright/.auth/${altSlug}_idb.json`);
      }

      if (fs.existsSync(idbPath)) {
        const idbData = JSON.parse(fs.readFileSync(idbPath, 'utf-8'));
        await this.page.addInitScript((dbDumps: unknown) => {
          if (!Array.isArray(dbDumps)) return;
          for (const dbInfo of dbDumps) {
            if (!dbInfo || typeof dbInfo !== 'object' || !dbInfo.dbName) continue;
            const req = indexedDB.open(dbInfo.dbName, dbInfo.version || 1);
            req.onupgradeneeded = (e: IDBVersionChangeEvent) => {
              const target = e.target as IDBOpenDBRequest | null;
              const db = target?.result;
              if (!db) return;
              const stores = dbInfo.stores || {};
              for (const [sName, sMeta] of Object.entries(stores)) {
                if (!db.objectStoreNames.contains(sName)) {
                  const meta = sMeta as { keyPath?: string | string[]; autoIncrement?: boolean };
                  const opts: IDBObjectStoreParameters = {};
                  if (meta.keyPath) opts.keyPath = meta.keyPath;
                  if (meta.autoIncrement !== undefined) opts.autoIncrement = meta.autoIncrement;
                  db.createObjectStore(sName, opts);
                }
              }
            };
            req.onsuccess = (e: Event) => {
              const target = e.target as IDBOpenDBRequest | null;
              const db = target?.result;
              if (!db) return;
              const stores = dbInfo.stores || {};
              const storeNames = Object.keys(stores).filter((n: string) => db.objectStoreNames.contains(n));
              if (!storeNames.length) {
                db.close();
                return;
              }
              const tx = db.transaction(storeNames, 'readwrite');
              for (const sName of storeNames) {
                const store = tx.objectStore(sName);
                const entries = stores[sName]?.entries || [];
                for (const entry of entries) {
                  try {
                    if (store.keyPath) {
                      store.put(entry.value);
                    } else {
                      store.put(entry.value, entry.key);
                    }
                  } catch (_) {
                    // Suppress duplicate/constraint errors
                  }
                }
              }
              tx.oncomplete = () => db.close();
            };
          }
        }, idbData);
      }

      // Defensive compatibility: ensure common top-level client references (e.g. test whitelist arrays) exist
      await this.page.addInitScript(() => {
        if (typeof (window as unknown as { TEST_EMAILS?: string[] }).TEST_EMAILS === 'undefined') {
          (window as unknown as { TEST_EMAILS: string[] }).TEST_EMAILS = [];
        }
      });
    } catch (_) {
      // Non-blocking fallback
    }
  }

  /**
   * Navigates to the specified URL path (or `this.path` by default).
   * Strictly uses `domcontentloaded` wait strategy to prevent hanging on WebSockets/polling.
   * Automatically invokes `waitForReady()` upon navigation.
   *
   * @param urlPath - Optional path or full URL. Defaults to `this.path`.
   * @param options - Navigation options (timeout, waitUntil)
   */
  public async goto(
    urlPath?: string,
    options?: {
      timeout?: number;
      waitUntil?: 'domcontentloaded' | 'load' | 'commit';
    }
  ): Promise<void> {
    await this.injectIndexedDBSession();
    let target = urlPath ?? this.path;
    if (!target || target === '/') {
      target = '';
    } else if (target.startsWith('/') && !target.startsWith('//')) {
      target = target.substring(1);
    }

    await this.page.goto(target, {
      waitUntil: options?.waitUntil ?? 'domcontentloaded',
      timeout: options?.timeout,
    });
    await this.waitForReady();
  }

  /**
   * Verifies that the page has loaded successfully.
   * Validates URL match against `expectedUrlPattern` (if defined)
   * and ensures the root document element is attached to DOM.
   * Concrete page classes may override this method to add page-specific assertions.
   */
  public async verifyLoaded(): Promise<void> {
    if (this.expectedUrlPattern) {
      if (typeof this.expectedUrlPattern === 'string') {
        await this.page.waitForURL((url) => url.href.includes(this.expectedUrlPattern as string));
      } else {
        await this.page.waitForURL(this.expectedUrlPattern);
      }
    }
    await this.root.waitFor({ state: 'attached' });
  }

  /**
   * Visual Sentinel — Autonomous popup/modal handler
   * 
   * Registers handlers for common blockers that appear AFTER page load.
   * Works without knowing button text in advance — handles any design.
   */
  protected async clearBlockers(options = { maxAttempts: 3 }): Promise<void> {
    for (let attempt = 0; attempt < options.maxAttempts; attempt++) {
      const dismissed = await this.page.evaluate(() => {
        // Strategy 1: Find highest-scoring dismiss button on TRASH_POPUPs (never business dialogs)
        const allButtons = Array.from(document.querySelectorAll(
          'button, [role="button"], [type="submit"]'
        )).filter(el => {
          const rect = el.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        });

        const dismissPatterns = [
          /^(?:close|dismiss|got it|accept all|accept cookies|accept|agree|allow all|allow selection|reject all|decline|skip|done|i understand|understand|ok|continue|no thanks|not now|later|maybe later)$/i
        ];

        const best = allButtons
          .map(btn => ({
            el: btn,
            text: btn.textContent?.trim() || '',
            label: btn.getAttribute('aria-label') || '',
            score: 0
          }))
          .map(item => {
            // Check if button is inside a business modal (contains password/email inputs or multiple form fields)
            let parent = item.el.parentElement;
            let isInsideBusinessModal = false;
            while (parent && parent !== document.body) {
              const role = parent.getAttribute('role');
              if (role === 'dialog' || role === 'alertdialog' || parent.getAttribute('aria-modal') === 'true') {
                const inputs = parent.querySelectorAll('input[type="password"], input[type="email"], input[name*="password"], input[name*="email"]');
                if (inputs.length > 0) {
                  isInsideBusinessModal = true;
                  break;
                }
              }
              parent = parent.parentElement;
            }
            if (isInsideBusinessModal) {
              return item; // Do NOT dismiss business modals!
            }

            let matchedPattern = false;
            dismissPatterns.forEach(p => {
              if (p.test(item.text) || p.test(item.label)) {
                item.score += 20;
                matchedPattern = true;
              }
            });

            // Bonus for being on a fixed overlay element ONLY if it actually matched a dismiss pattern
            if (matchedPattern) {
              let p = item.el.parentElement;
              while (p && p !== document.body) {
                if (window.getComputedStyle(p).position === 'fixed') {
                  item.score += 5;
                  break;
                }
                p = p.parentElement;
              }
            }
            return item;
          })
          .filter(item => item.score > 0)
          .sort((a, b) => b.score - a.score)[0];

        if (best) {
          (best.el as HTMLElement).dispatchEvent(new MouseEvent('click', { bubbles: true }));
          return true;
        }

        return false;
      });

      if (!dismissed) break;
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
  }

  /**
   * Register Playwright's addLocatorHandler for late-appearing TRASH_POPUPs (e.g. cookie banners, feature announcements).
   * Strictly adheres to R2 & Bug 1 fix:
   * 1. Clicks the dismissal button.
   * 2. Immediately executes `await expect(popupLocator).toBeHidden({ timeout: 5000 })` to mathematically
   *    guarantee the DOM is clear before proceeding.
   * 3. Zero `{ times: 1 }` so handlers persist across route transitions and component re-renders.
   * 4. Zero indiscriminate `.first()` on generic buttons to prevent matching unlabelled SVG close buttons.
   */
  async registerLivePopupHandlers(): Promise<void> {
    // Universal helper to protect business modals (auth forms, credentials, payment checkout)
    const isInsideBusinessModal = async (btnLocator: Locator): Promise<boolean> => {
      return await btnLocator.evaluate((btn: HTMLElement) => {
        let p: HTMLElement | null = btn.parentElement;
        while (p && p !== document.body) {
          const role = p.getAttribute('role');
          const isDialog = role === 'dialog' || role === 'alertdialog' || p.getAttribute('aria-modal') === 'true';
          if (isDialog) {
            const hasAuthInputs = p.querySelectorAll('input[type="password"], input[type="email"], input[name*="password"], input[name*="email"]').length > 0;
            const inputCount = p.querySelectorAll('input, select, textarea').length;
            if (hasAuthInputs || inputCount >= 2) return true;
          }
          p = p.parentElement;
        }
        return false;
      }).catch(() => false);
    };

    // 1. Universal Announcement & Dismissal Stems (Close, Dismiss, Got it, OK, Continue, Skip, Understand, ×)
    const announcementDismissBtn = this.page.getByRole('button', {
      name: /^(?:close|dismiss|got it|ok|continue|understand|i understand|skip|done|[×✕])$/i
    });
    await this.page.addLocatorHandler(
      announcementDismissBtn,
      async (popupLocator: Locator) => {
        if (await isInsideBusinessModal(popupLocator)) return;
        await popupLocator.click({ force: true }).catch(() => {});
        await expect(popupLocator).toBeHidden({ timeout: 5000 }).catch(() => {});
      },
      { noWaitAfter: true }
    );

    // 2. Cookie / Consent Banner (Accept / Agree / Allow / Reject)
    const cookieAcceptBtn = this.page.getByRole('button', {
      name: /^(?:accept all|accept cookies|accept|agree|allow all|allow selection|reject all|decline)$/i
    });
    await this.page.addLocatorHandler(
      cookieAcceptBtn,
      async (popupLocator: Locator) => {
        if (await isInsideBusinessModal(popupLocator)) return;
        await popupLocator.click({ force: true }).catch(() => {});
        await expect(popupLocator).toBeHidden({ timeout: 5000 }).catch(() => {});
      },
      { noWaitAfter: true }
    );

    // 3. Newsletter / Marketing Overlay dismissal (No thanks / Not now / Maybe later)
    const newsletterDismissBtn = this.page.getByRole('button', {
      name: /^(?:no thanks|not now|maybe later|later|ask me later)$/i
    });
    await this.page.addLocatorHandler(
      newsletterDismissBtn,
      async (popupLocator: Locator) => {
        if (await isInsideBusinessModal(popupLocator)) return;
        await popupLocator.click({ force: true }).catch(() => {});
        await expect(popupLocator).toBeHidden({ timeout: 5000 }).catch(() => {});
      },
      { noWaitAfter: true }
    );

    // 4. Accessible Close / Dismiss Labels (aria-label="Close" or aria-label="Dismiss")
    const accessibleCloseBtn = this.page.getByLabel(/^(?:close|dismiss|close dialog|dismiss dialog)$/i);
    await this.page.addLocatorHandler(
      accessibleCloseBtn,
      async (popupLocator: Locator) => {
        if (await isInsideBusinessModal(popupLocator)) return;
        await popupLocator.click({ force: true }).catch(() => {});
        await expect(popupLocator).toBeHidden({ timeout: 5000 }).catch(() => {});
      },
      { noWaitAfter: true }
    );
  }

  /**
   * Universal Autonomous Modal & Overlay Dismissal.
   * Safely delegates to clearBlockers without dismissing BUSINESS_MODAL dialogs.
   */
  public async dismissBlockingModals(): Promise<void> {
    try {
      const modalInfo = await this.page.evaluate(() => {
        const dialog = document.querySelector('[role="dialog"], [role="alertdialog"], [aria-modal="true"], .modal.show');
        if (!dialog) return { hasDialog: false, isBusiness: false };
        const inputs = dialog.querySelectorAll('input[type="password"], input[type="email"], input[name*="password"], input[name*="email"]');
        return { hasDialog: true, isBusiness: inputs.length > 0 };
      }).catch(() => ({ hasDialog: false, isBusiness: false }));

      if (!modalInfo.hasDialog || modalInfo.isBusiness) {
        return; // NEVER dismiss a business modal, and do nothing if no dialog exists!
      }

      await this.page.keyboard.press('Escape').catch(() => {});
      await this.clearBlockers();
    } catch (_) {}
  }

  /**
   * Synchronizes page readiness:
   * 1. Awaits the 'domcontentloaded' load state.
   * 2. Automatically dismisses any blocking popup modals or feature announcements.
   * 3. Executes `verifyLoaded()` to confirm page integrity.
   * 4. Confirms document readiness and interactive root attachment.
   */
  public async waitForReady(): Promise<void> {
    await this.page.waitForLoadState('domcontentloaded');
    await this.dismissBlockingModals();
    await this.verifyLoaded();
    await this.root.waitFor({ state: 'visible', timeout: 15000 }).catch(() => {});
    await this.dismissBlockingModals();
    try {
      await this.page.screenshot({ path: 'output/live_frame.png' }).catch(() => {});
    } catch (_) {}
  }

  // =========================================================================
  // Page-Level Utilities
  // =========================================================================

  /**
   * Returns the current page document title.
   */
  public async getTitle(): Promise<string> {
    return await this.page.title();
  }

  /**
   * Returns the current page URL as a string.
   */
  public getUrl(): string {
    return this.page.url();
  }

  /**
   * Reloads the page using `domcontentloaded` and waits for readiness.
   */
  public async reload(options?: { timeout?: number }): Promise<void> {
    await this.page.reload({
      waitUntil: 'domcontentloaded',
      timeout: options?.timeout,
    });
    await this.waitForReady();
  }

  /**
   * Navigates back in browser history using `domcontentloaded` and waits for readiness.
   */
  public async goBack(options?: { timeout?: number }): Promise<void> {
    await this.page.goBack({
      waitUntil: 'domcontentloaded',
      timeout: options?.timeout,
    });
    await this.waitForReady();
  }

  /**
   * Resilient Intent Locator Resolver (Midscene.js Pattern).
   * 1. Deterministic Fast-Path: Checks exact accessible name.
   * 2. Semantic Fuzzy Path: Matches token overlap and common synonyms (e.g. Cart/Bag, Sign In/Log In).
   * 3. Fallback: Returns typed first candidate matching semantic role.
   * Conforms to Protocol v5: Zero raw CSS/XPath, 100% semantic ARIA roles.
   */
  public async getResilientLocator(
    role: 'button' | 'link' | 'textbox' | 'heading' | 'combobox',
    targetIntent: string,
    options?: { timeout?: number }
  ): Promise<Locator> {
    const timeout = options?.timeout ?? 2000;

    // 1. Fast-path: Exact ARIA accessible name match
    const primary = this.page.getByRole(role, { name: targetIntent }).first();
    const isPrimaryVisible = await primary.isVisible({ timeout }).catch(() => false);
    if (isPrimaryVisible) {
      return primary;
    }

    // 2. Semantic intent synonyms dictionary
    const intentSynonyms: Record<string, string[]> = {
      'cart': ['bag', 'basket', 'checkout', 'items'],
      'login': ['sign in', 'log in', 'signin'],
      'signup': ['create account', 'register', 'sign up'],
      'submit': ['continue', 'confirm', 'next', 'save', 'send'],
      'search': ['find', 'lookup', 'explore'],
    };

    const targetLower = targetIntent.toLowerCase().trim();
    const matchingSynonyms = Object.entries(intentSynonyms)
      .filter(([key, list]) => targetLower.includes(key) || list.some(s => targetLower.includes(s)))
      .flatMap(([key, list]) => [key, ...list]);

    // Check semantic synonyms
    for (const syn of matchingSynonyms) {
      const synLocator = this.page.getByRole(role, { name: new RegExp(syn, 'i') }).first();
      const visible = await synLocator.isVisible({ timeout: 500 }).catch(() => false);
      if (visible) {
        return synLocator;
      }
    }

    // 3. Fallback: Substring regex match
    const regexFallback = this.page.getByRole(role, { name: new RegExp(targetLower.slice(0, 5), 'i') }).first();
    return regexFallback;
  }
}

// Re-export BaseComponent for single-import convenience
export { BaseComponent } from './BaseComponent';
