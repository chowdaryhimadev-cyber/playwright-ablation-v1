"""
utils/base_pom_templates.py
===========================
Self-healing provider for canonical BaseComponent.ts and BasePage.ts.
Guarantees that foundational POM classes always exist in output/pages/.
"""

from pathlib import Path

BASE_COMPONENT_TS = """import { type Page, type Locator } from '@playwright/test';
import { captureScopedRole } from './_qa/query_evidence';

/**
 * Canonical BaseComponent class for Page Object Model architecture.
 * Enforces `this.root` scoping for all descendant element queries.
 * Conforms to AGENTS.md Protocol v5 (Strict POM Architecture & Zero Static Data).
 */
export abstract class BaseComponent {
  /** Playwright Page instance */
  public readonly page: Page;

  /** Scoped root locator for this component */
  public readonly root: Locator;

  /**
   * Constructs a BaseComponent scoped to the given root Locator.
   *
   * @param page - Playwright Page object
   * @param root - Scoped root Locator representing this component in the DOM
   */
  constructor(page: Page, root: Locator) {
    if (!page) {
      throw new Error('[BaseComponent] "page" parameter is required.');
    }
    if (!root) {
      throw new Error('[BaseComponent] "root" parameter is required.');
    }
    this.page = page;
    this.root = root;
  }

  // =========================================================================
  // Scoped Locator Queries (All queries resolve strictly within this.root)
  // =========================================================================

  /**
   * Locates descendant elements matching the ARIA role and accessible name.
   */
  public getByRole(
    role: Parameters<Locator['getByRole']>[0],
    options?: Parameters<Locator['getByRole']>[1]
  ): Locator {
    return captureScopedRole(this.page, this.root, role, options);
  }

  /**
   * Locates descendant elements by text substring or RegExp.
   */
  public getByText(
    text: Parameters<Locator['getByText']>[0],
    options?: Parameters<Locator['getByText']>[1]
  ): Locator {
    return this.root.getByText(text, options);
  }

  /**
   * Locates descendant form controls by associated label text.
   */
  public getByLabel(
    text: Parameters<Locator['getByLabel']>[0],
    options?: Parameters<Locator['getByLabel']>[1]
  ): Locator {
    return this.root.getByLabel(text, options);
  }

  /**
   * Locates descendant input controls by placeholder text.
   */
  public getByPlaceholder(
    text: Parameters<Locator['getByPlaceholder']>[0],
    options?: Parameters<Locator['getByPlaceholder']>[1]
  ): Locator {
    return this.root.getByPlaceholder(text, options);
  }

  /**
   * Locates descendant images or elements by alt text.
   */
  public getByAltText(
    text: Parameters<Locator['getByAltText']>[0],
    options?: Parameters<Locator['getByAltText']>[1]
  ): Locator {
    return this.root.getByAltText(text, options);
  }

  /**
   * Locates descendant elements by title attribute.
   */
  public getByTitle(
    text: Parameters<Locator['getByTitle']>[0],
    options?: Parameters<Locator['getByTitle']>[1]
  ): Locator {
    return this.root.getByTitle(text, options);
  }

  /**
   * Locates descendant elements by test ID attribute.
   */
  public getByTestId(
    testId: Parameters<Locator['getByTestId']>[0]
  ): Locator {
    return this.root.getByTestId(testId);
  }

  /**
   * Scopes generic sub-locator queries to descendants of this component root.
   */
  public locator(
    selector: string,
    options?: Parameters<Locator['locator']>[1]
  ): Locator {
    return this.root.locator(selector, options);
  }

  // =========================================================================
  // State Inspection Helpers
  // =========================================================================

  /**
   * Checks if the component root is currently visible in the viewport.
   */
  public async isVisible(): Promise<boolean> {
    return await this.root.isVisible();
  }

  /**
   * Checks if the component root is currently hidden or detached.
   */
  public async isHidden(): Promise<boolean> {
    return await this.root.isHidden();
  }

  /**
   * Checks if the component root element is enabled.
   */
  public async isEnabled(): Promise<boolean> {
    return await this.root.isEnabled();
  }

  /**
   * Checks if the component root element is editable.
   */
  public async isEditable(): Promise<boolean> {
    return await this.root.isEditable();
  }

  // =========================================================================
  // Lifecycle & Waiting Helpers
  // =========================================================================

  /**
   * Waits until the component root element becomes visible.
   */
  public async waitForVisible(timeout?: number): Promise<void> {
    await this.root.waitFor({ state: 'visible', timeout });
  }

  /**
   * Waits until the component root element becomes hidden or detached.
   */
  public async waitForHidden(timeout?: number): Promise<void> {
    await this.root.waitFor({ state: 'hidden', timeout });
  }

  /**
   * Waits until the component root element is attached to the DOM.
   */
  public async waitForAttached(timeout?: number): Promise<void> {
    await this.root.waitFor({ state: 'attached', timeout });
  }

  /**
   * Waits until the component root element is detached from the DOM.
   */
  public async waitForDetached(timeout?: number): Promise<void> {
    await this.root.waitFor({ state: 'detached', timeout });
  }

  // =========================================================================
  // Element Actions & Content Inspection
  // =========================================================================

  /**
   * Clicks the component root element.
   */
  public async click(options?: Parameters<Locator['click']>[0]): Promise<void> {
    await this.root.click(options);
  }

  /**
   * Hovers over the component root element.
   */
  public async hover(options?: Parameters<Locator['hover']>[0]): Promise<void> {
    await this.root.hover(options);
  }

  /**
   * Scrolls the component root element into view if not already visible.
   */
  public async scrollIntoView(options?: Parameters<Locator['scrollIntoViewIfNeeded']>[0]): Promise<void> {
    await this.root.scrollIntoViewIfNeeded(options);
  }

  /**
   * Retrieves the text content of the component root.
   */
  public async textContent(options?: Parameters<Locator['textContent']>[0]): Promise<string | null> {
    return await this.root.textContent(options);
  }

  /**
   * Retrieves the inner text of the component root.
   */
  public async innerText(options?: Parameters<Locator['innerText']>[0]): Promise<string> {
    return await this.root.innerText(options);
  }

  /**
   * Retrieves an attribute value from the component root.
   */
  public async getAttribute(
    name: string,
    options?: Parameters<Locator['getAttribute']>[1]
  ): Promise<string | null> {
    return await this.root.getAttribute(name, options);
  }

  /**
   * Framework-safe input filling for React, Vue, Angular, and Next.js controlled forms.
   * Focuses, clears, types key-by-key, and dispatches synthetic bubbling 'input' and 'change' events.
   *
   * @param targetLocator - The form control Locator to fill
   * @param text - The string value to enter
   * @param options - Optional configuration (e.g. clearFirst)
   */
  public async fillInput(
    targetLocator: Locator,
    text: string,
    options?: { clearFirst?: boolean }
  ): Promise<void> {
    const loc = targetLocator ?? this.root;
    await loc.focus();
    if (options?.clearFirst !== false) {
      await loc.fill('');
    }
    await loc.pressSequentially(text, { delay: 15 });
    await loc.evaluate((el: HTMLElement) => {
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }).catch(() => {});
  }

  /**
   * Sub-component factory: instantiates a nested child component scoped within this root.
   */
  public createComponent<T extends BaseComponent>(
    ComponentClass: new (page: Page, root: Locator) => T,
    subRoot: Locator
  ): T {
    return new ComponentClass(this.page, subRoot);
  }
}
"""

BASE_PAGE_TS = """import { type Page, type Locator } from '@playwright/test';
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

  /**
   * Constructs a BasePage instance.
   * Automatically roots the component at the document root (`:root`).
   *
   * @param page - Playwright Page object
   * @param root - Optional custom root Locator (defaults to `page.locator(':root')`)
   */
  constructor(page: Page, root?: Locator) {
    super(page, root ?? page.locator(':root'));
  }

  // =========================================================================
  // Navigation & Lifecycle Management
  // =========================================================================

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
    let target = urlPath ?? this.path;
    if (!target) {
      target = '/';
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
   * Synchronizes page readiness:
   * 1. Awaits the 'domcontentloaded' load state.
   * 2. Executes `verifyLoaded()` to confirm page integrity.
   */
  public async waitForReady(): Promise<void> {
    await this.page.waitForLoadState('domcontentloaded');
    await this.verifyLoaded();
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
   * Waits for the page URL to match the specified pattern using `domcontentloaded`.
   */
  public async waitForURL(
    url: string | RegExp | ((url: URL) => boolean),
    options?: { timeout?: number }
  ): Promise<void> {
    await this.page.waitForURL(url, {
      waitUntil: 'domcontentloaded',
      timeout: options?.timeout,
    });
  }
}

// Re-export BaseComponent for single-import convenience
export { BaseComponent } from './BaseComponent';
"""



_LEGACY_BASE_PAGE_TS = BASE_PAGE_TS
_FOUNDATION_OVERLAY_MEMBERS = r"""
  private static readonly overlayHandlerPages = new WeakSet<Page>();

  private async registerFoundationOverlayHandler(): Promise<void> {
    if (BasePage.overlayHandlerPages.has(this.page)) return;
    const dismiss = this.page.getByRole('button', {
      name: /^(?:accept(?: all| cookies)?|agree|allow all|got it(?:, thanks!)?|no thanks|not now|maybe later)$/i,
    });
    await this.page.addLocatorHandler(dismiss, async popup => {
      if (await popup.count() !== 1) return;
      const supported = await popup.evaluate(element => {
        let parent = element.parentElement;
        while (parent && parent !== document.body) {
          const style = getComputedStyle(parent);
          const box = parent.getBoundingClientRect();
          const role = parent.getAttribute('role');
          const overlay = role === 'dialog' || role === 'alertdialog'
            || parent.getAttribute('aria-modal') === 'true'
            || (style.position === 'fixed' && box.width >= innerWidth * 0.8
                && box.height >= innerHeight * 0.8);
          if (overlay) {
            const controls = Array.from(parent.getElementsByTagName('*'));
            const text = parent.innerText || parent.textContent || '';
            const nuisance = /\b(?:cookies?|newsletter|announcement|marketing|promotion)\b/i.test(text);
            const business = /\b(?:authorization|permissions?|payment|purchase|delete|checkout)\b/i.test(text);
            return nuisance && !business && !controls.some(control => ['INPUT', 'TEXTAREA', 'SELECT'].includes(control.tagName)
              || control.getAttribute('role') === 'tablist');
          }
          parent = parent.parentElement;
        }
        return false;
      });
      if (!supported) return;
      await popup.click();
      // Verify dismissal without introducing an unplanned product assertion.
      await popup.waitFor({ state: 'hidden' });
    }, { noWaitAfter: true });
    BasePage.overlayHandlerPages.add(this.page);
  }
"""
BASE_PAGE_TS = BASE_PAGE_TS.replace(
    "import { type Page, type Locator } from '@playwright/test';",
    "import { type Page, type Locator } from '@playwright/test';",
).replace(
    'export abstract class BasePage extends BaseComponent {',
    'export abstract class BasePage extends BaseComponent {' + _FOUNDATION_OVERLAY_MEMBERS,
).replace(
    '    await this.page.goto(target, {',
    '    await this.registerFoundationOverlayHandler();\n    await this.page.goto(target, {',
)


def ensure_base_pom_files(pages_dir: Path = Path("output/pages")) -> None:
    """Ensures BaseComponent.ts and BasePage.ts exist on disk."""
    from engine.run_workspace import owned_state_path
    pages_dir = owned_state_path(pages_dir)
    pages_dir.mkdir(parents=True, exist_ok=True)
    from utils.failure_observation_codegen import QUERY_SOURCE
    query_helper = pages_dir / '_qa' / 'query_evidence.ts'
    query_helper.parent.mkdir(parents=True, exist_ok=True)
    query_helper.write_bytes(QUERY_SOURCE.read_bytes())
    base_component = pages_dir / "BaseComponent.ts"
    base_page = pages_dir / "BasePage.ts"

    legacy = BASE_COMPONENT_TS.replace("import { captureScopedRole } from './_qa/query_evidence';\n", '').replace(
        'return captureScopedRole(this.page, this.root, role, options);', 'return this.root.getByRole(role, options);')
    if (not base_component.exists() or base_component.stat().st_size < 100
            or base_component.read_text(encoding='utf-8').strip() == legacy.strip()):
        base_component.write_text(BASE_COMPONENT_TS.strip() + "\n", encoding="utf-8")

    if (not base_page.exists() or base_page.stat().st_size < 100
            or base_page.read_text(encoding="utf-8").strip() == _LEGACY_BASE_PAGE_TS.strip()):
        base_page.write_text(BASE_PAGE_TS.strip() + "\n", encoding="utf-8")
