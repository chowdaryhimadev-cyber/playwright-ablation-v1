import { type Page, type Locator } from '@playwright/test';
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
   * Clicks the component root element with reactive pointer-interception recovery (Feature 1).
   * 1. Attempts standard click without `force: true` so Playwright actionability checks
   *    and registered `addLocatorHandler` checkpoints run normally.
   * 2. If a pointer-interception error occurs (e.g. subtree/backdrop intercepts pointer events),
   *    reactively attempts an Escape dispatch to dismiss transient overlays.
   * 3. Bounded retry: exactly 1 retry (Protocol v5 Section 4: bounded retries).
   * 4. If failure persists, rethrows the authentic error so failure is truthfully reported.
   */
  public async click(options?: Parameters<Locator['click']>[0]): Promise<void> {
    await this.resilientClick(options);
  }

  /**
   * Resilient Click with Reactive Pointer-Interception Recovery.
   */
  public async resilientClick(options?: Parameters<Locator['click']>[0]): Promise<void> {
    try {
      await this.root.click(options);
    } catch (err: unknown) {
      const errMsg = err instanceof Error ? err.message : String(err);
      const isPointerInterception =
        errMsg.includes('intercepts pointer events') ||
        errMsg.includes('element is not visible') ||
        errMsg.includes('outside of the viewport') ||
        errMsg.includes('subtree intercepts pointer');

      if (!isPointerInterception || options?.force) {
        throw err;
      }

      // Reactive recovery attempt (bound to 1 retry)
      try {
        await this.page.keyboard.press('Escape').catch(() => {});
        await this.page.waitForLoadState('domcontentloaded').catch(() => {});
      } catch (_) {
        // Non-blocking
      }

      // Bounded retry (max 1 retry)
      await this.root.click(options);
    }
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
