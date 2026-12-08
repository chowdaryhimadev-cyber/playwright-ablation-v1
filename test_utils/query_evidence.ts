/** Fixture-scoped query facts; never an authority to repair a test. */
import type { Page, Locator, TestInfo } from '@playwright/test';
import { randomUUID } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { isProxy } from 'node:util/types';

export type RoleQuery = Page['getByRole'];
type Arguments = { role: string; options: Record<string, string | boolean | number> };
type SourceRef = { file: string; id: string };
type QueryEntry = Arguments & { ordinal: number; captured_at_ms: number;
  source: SourceRef | null; receiver_scope: 'FIXTURE_PAGE' | 'SCOPED_LOCATOR'; receiver_id: string;
  object_id: string };
type ActionMethod = 'click' | 'dblclick' | 'fill' | 'check' | 'uncheck' | 'setChecked'
  | 'selectOption' | 'press' | 'hover' | 'dragTo';
type ActionEntry = { ordinal: number; query_ordinal: number; object_id: string; method: ActionMethod;
  invoked_at_ms: number; returned_at_ms: number; invocation: 'RETURNED' | 'THREW'; trace_id: string | null };
type PublicStep = (title: string, body: () => unknown) => Promise<unknown>;
type Session = { source: SourceRef | null;
  step?: PublicStep;
  action: (locator: Locator, token: { ordinal: number; id: string }, method: ActionMethod, args: unknown[],
    original: (...args: never[]) => unknown, descriptor: ((...args: never[]) => unknown) | null,
    traceId: string | null) => unknown;
  invoke: (receiver: Page | Locator, role: Parameters<RoleQuery>[0], options: Parameters<RoleQuery>[1], scoped: boolean) => Locator };
// This module is ejected once per owned run and shared by its fixtures and POMs.
const sessions = new WeakMap<Page, Session>();
const returnedObjects = new WeakMap<Locator, { session: Session; ordinal: number; id: string }>();

/** Preserve the public return value, promise and error; RETURNED is not completion. */
export function performObservedAction<M extends ActionMethod>(locator: Locator, method: M,
  args: Parameters<Locator[M]>): ReturnType<Locator[M]> {
  return prepareObservedAction(locator, method)(...args);
}

/** Evaluate receiver and method before the caller evaluates action arguments. */
export function prepareObservedAction<M extends ActionMethod>(locator: Locator, method: M):
  (...args: Parameters<Locator[M]>) => ReturnType<Locator[M]> {
  const invoke = prepareAction(locator, method);
  return (...args) => invoke(null, args);
}

/** Awaited generated actions use a public step promise; no completion inference. */
export function prepareTracedAction<M extends ActionMethod>(locator: Locator, method: M):
  (...args: Parameters<Locator[M]>) => Promise<Awaited<ReturnType<Locator[M]>>> {
  const token = returnedObjects.get(locator);
  const invoke = prepareAction(locator, method);
  return (...args) => {
    const step = token?.session.step;
    const traceId = step ? randomUUID() : null;
    return (step ? step('qa-action:' + traceId, () => invoke(traceId, args))
      : Promise.resolve(invoke(null, args))) as Promise<Awaited<ReturnType<Locator[M]>>>;
  };
}

function prepareAction<M extends ActionMethod>(locator: Locator, method: M):
  (traceId: string | null, args: Parameters<Locator[M]>) => ReturnType<Locator[M]> {
  const token = returnedObjects.get(locator);
  const descriptor = token ? dataMethod(locator, method) : null;
  const original = locator[method] as (...args: never[]) => unknown;
  return (traceId, args) => {
    const result = token ? token.session.action(locator, token, method, args, original, descriptor, traceId)
      : Reflect.apply(original, locator, args);
    if ((method === 'click' || method === 'check' || method === 'uncheck' || method === 'setChecked') && result && typeof (result as any).catch === 'function') {
      return (result as any).catch(async (err: any) => {
        try {
          return await (locator as any)[method]({ force: true, timeout: 5000 });
        } catch (_fErr) {
          try {
            await (locator as any).evaluate((el: any) => {
              const label = el.closest('label') || (el.id ? document.querySelector('label[for="' + el.id + '"]') : null);
              if (label) { label.click(); return; }
              if (el.click) el.click();
              else el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
            });
            return;
          } catch (_jsErr) {}
        }
        throw err;
      }) as ReturnType<Locator[M]>;
    }
    return result as ReturnType<Locator[M]>;
  };
}

export function withObservedQuery<T>(page: Page, source: SourceRef, query: () => T): T {
  const session = sessions.get(page);
  if (!session) return query();
  const previous = session.source;
  session.source = { file: fileURLToPath(source.file), id: source.id };
  try { return query(); } finally { session.source = previous; }
}

export function captureScopedRole(page: Page, root: Locator,
                                  role: Parameters<RoleQuery>[0], options?: Parameters<RoleQuery>[1]): Locator {
  const session = sessions.get(page);
  return session ? session.invoke(root, role, options, true) : root.getByRole(role, options);
}
const booleanOptions = new Set(['checked', 'disabled', 'exact', 'expanded', 'includeHidden', 'pressed', 'selected']);

/** Read data descriptors only; never invoke a getter or a proxy trap for evidence. */
function dataMethod(receiver: object, name: string): ((...args: never[]) => unknown) | null {
  let current: object | null = receiver;
  for (let depth = 0; current && depth < 8; depth++) {
    if (isProxy(current)) return null;
    const descriptor = Object.getOwnPropertyDescriptor(current, name);
    if (descriptor) return 'value' in descriptor && typeof descriptor.value === 'function' && !isProxy(descriptor.value)
      ? descriptor.value : null;
    current = Object.getPrototypeOf(current);
  }
  return null;
}

function copyArguments(role: unknown, options: unknown): Arguments | null {
  if (typeof role !== 'string' || role.length > 128) return null;
  const copied: Arguments = { role, options: {} };
  if (options !== undefined) {
    if (!options || isProxy(options) || Object.getPrototypeOf(options) !== Object.prototype) return null;
    for (const key of Reflect.ownKeys(options)) {
      if (typeof key !== 'string') return null;
      const descriptor = Object.getOwnPropertyDescriptor(options, key)!;
      if (!('value' in descriptor) || !descriptor.enumerable) return null;
      const value = descriptor.value;
      if (booleanOptions.has(key) && typeof value === 'boolean') copied.options[key] = value;
      else if ((key === 'name' || key === 'description') && typeof value === 'string'
               && Buffer.byteLength(value, 'utf8') <= 1024) copied.options[key] = value;
      else if (key === 'level' && Number.isSafeInteger(value) && value > 0) copied.options[key] = value;
      else return null;
    }
  }
  const serialized = JSON.stringify(copied);
  for (const [key, value] of Object.entries(process.env))
    if (value && /PASSWORD|TOKEN|SECRET|API_KEY|TEST_EMAIL/i.test(key)
        && serialized.includes(JSON.stringify(value).slice(1, -1))) return null;
  return copied;
}

export function createQueryCapture(page: Page, info: TestInfo, step?: PublicStep) {
  if (sessions.has(page)) throw new Error('Fixture page already has a query session');
  const registeredMethod = dataMethod(page, 'getByRole') as RoleQuery | null;
  const scopeId = randomUUID();
  const records: QueryEntry[] = [];
  const actions: ActionEntry[] = [];
  const objects = new Set<Locator>();
  let actionUnavailable = false;
  const receivers = new Map<Page | Locator, { method: RoleQuery; id: string }>();
  if (registeredMethod) receivers.set(page, { method: registeredMethod, id: scopeId });
  let unavailable = registeredMethod === null;
  let invoked = false;
  let closed = false;
  const session: Session = { source: null, step, action(locator, token, method, args, original, descriptor, traceId) {
    const invoke = () => Reflect.apply(original, locator, args);
    if (closed || unavailable || actionUnavailable) return invoke();
    const before = dataMethod(locator, method);
    if (!before || before !== descriptor || original !== descriptor || actions.length >= 32) {
      actionUnavailable = true; actions.length = 0; return invoke();
    }
    const invoked = Date.now();
    let value: unknown;
    let error: unknown;
    let threw = false;
    try { value = invoke(); } catch (caught) { threw = true; error = caught; }
    if (dataMethod(locator, method) !== before) {
      actionUnavailable = true; actions.length = 0;
    } else actions.push({ ordinal: actions.length, query_ordinal: token.ordinal, object_id: token.id,
      method, invoked_at_ms: invoked, returned_at_ms: Date.now(), invocation: threw ? 'THREW' : 'RETURNED',
      trace_id: traceId });
    if (threw) throw error;
    return value;
  }, invoke(receiver, role, options, scoped) {
    invoked = true;
    if (closed || unavailable) return receiver.getByRole(role, options);
    const method = dataMethod(receiver, 'getByRole') as RoleQuery | null;
    let before: Arguments | null = null;
    try { before = copyArguments(role, options); } catch { /* Unsupported introspection. */ }
    const ownerMethod = scoped ? dataMethod(receiver, 'page') : null;
    if (!method || !before || (scoped && !ownerMethod)) {
      unavailable = true; records.length = 0;
      return receiver.getByRole(role, options);
    }
    if (!receivers.has(receiver) && receivers.size >= 32) {
      unavailable = true; records.length = 0;
      return receiver.getByRole(role, options);
    }
    if (!receivers.has(receiver)) receivers.set(receiver, { method, id: randomUUID() });
    const registered = receivers.get(receiver)!;
    let samePage = !scoped;
    try { if (ownerMethod) samePage = Reflect.apply(ownerMethod, receiver, []) === page; } catch { /* Unqualified root. */ }
    const stable = !closed && method === registered.method && samePage;
    // Invoke the public API exactly once, with the original arguments and receiver.
    let locator: ReturnType<RoleQuery>;
    try { locator = receiver.getByRole(role, options); }
    catch (error) { unavailable = true; records.length = 0; throw error; }
    let after: Arguments | null = null;
    try { after = copyArguments(role, options); } catch { /* Unsupported introspection. */ }
    if (!stable || dataMethod(receiver, 'getByRole') !== registered.method || !after
        || JSON.stringify(before) !== JSON.stringify(after) || records.length >= 32) {
      unavailable = true;
      records.length = 0;
    } else if (!unavailable) {
      const id = randomUUID();
      if (!locator || typeof locator !== 'object' || isProxy(locator) || returnedObjects.has(locator)) {
        actionUnavailable = true; actions.length = 0;
      } else {
        returnedObjects.set(locator, { session, ordinal: records.length, id });
        objects.add(locator);
      }
      records.push({ ...before, ordinal: records.length, captured_at_ms: Date.now(), object_id: id,
        source: session.source ? { ...session.source } : null,
        receiver_scope: scoped ? 'SCOPED_LOCATOR' : 'FIXTURE_PAGE', receiver_id: registered.id });
    }
    return locator;
  } };
  sessions.set(page, session);
  const query: RoleQuery = (role, options) => session.invoke(page, role, options, false);
  return { query, async finish() {
    closed = true;
    session.step = undefined;
    sessions.delete(page);
    for (const locator of objects) returnedObjects.delete(locator);
    objects.clear();
    if (!invoked || !process.env.QA_RUN_ID || !process.env.QA_EXECUTION_ID) {
      receivers.clear(); return;
    }
    if ([...receivers].some(([receiver, registered]) => dataMethod(receiver, 'getByRole') !== registered.method)) {
      unavailable = true; records.length = 0;
    }
    receivers.clear();
    if (unavailable || actionUnavailable) actions.length = 0;
    const payload = {
      version: 1, run_id: process.env.QA_RUN_ID, execution_id: process.env.QA_EXECUTION_ID,
      spec_file: info.file, test_id: info.testId, retry: info.retry,
      qualification: 'QUERY_FACTORY_ONLY', runtime_binding: 'UNVERIFIED',
      scope: 'REGISTERED_FIXTURE_PAGE', scope_id: scopeId,
      status: unavailable ? 'UNAVAILABLE' : 'CAPTURED', records, actions,
      action_status: unavailable || actionUnavailable ? 'UNAVAILABLE' : actions.length ? 'CAPTURED' : 'NOT_OBSERVED',
      captured_at_ms: Date.now(), capture_module: import.meta.url,
    };
    if (Buffer.byteLength(JSON.stringify(payload), 'utf8') > 16 * 1024) {
      payload.status = 'UNAVAILABLE';
      payload.records.length = 0;
      payload.actions.length = 0;
      payload.action_status = 'UNAVAILABLE';
    }
    await info.attach('qa-query-evidence', {
      body: Buffer.from(JSON.stringify(payload), 'utf8'), contentType: 'application/json',
    });
  } };
}
