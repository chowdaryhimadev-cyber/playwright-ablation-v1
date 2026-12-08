/** Deterministic resource accounting; no inferred endpoints, IDs or successful cleanup. */
import type { APIRequestContext, TestInfo } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { fileURLToPath } from 'node:url';

export interface ResourceFixture {
  fixture_id: string;
  setup_endpoint: string;
  setup_method: string;
  setup_payload: Record<string, unknown>;
  id_field: string;
  teardown_endpoint: string | null;
  teardown_method: string;
  verification_endpoint: string | null;
  absence_statuses: number[];
}

interface Probe {
  stage: 'creation' | 'presence' | 'deletion' | 'absence';
  status: number;
  identity_hash: string | null;
}
interface Journal {
  version: number;
  revision: number;
  run_id: string;
  check_id: string;
  fixture_id: string;
  test_id: string;
  spec_file: string;
  retry: number;
  resource_token: string;
  source_file: string;
  source_hash: string;
  state: 'INTENT' | 'CREATED' | 'COMPLETE' | 'ERROR';
  error_kind: string | null;
  probes: Probe[];
}
interface Tracked {
  fixture: ResourceFixture;
  id: string | null;
  journal: Journal;
  output: string;
}
interface CleanupPlan {
  version: number;
  run_id: string;
  checks: Array<{ check_id: string; fixture_id: string; spec_file: string; source_hash: string }>;
}

const sourceFile = fileURLToPath(import.meta.url);
const digest = (value: string | Buffer): string => crypto.createHash('sha256').update(value).digest('hex');

export class ResourceLifecycle {
  private records: Tracked[] = [];
  private baseURL: string;
  constructor(private request: APIRequestContext, private testInfo: TestInfo) {
    this.baseURL = (process.env.BASE_URL || '').replace(/\/+$/, '');
  }

  private endpoint(template: string, id?: string): string {
    if (!template.startsWith('/') || template.startsWith('//') || template.includes('://'))
      throw new Error('Resource endpoint must be a declared relative application path');
    const suffix = id === undefined ? template : template.includes('{id}')
      ? template.replaceAll('{id}', encodeURIComponent(id)) : `${template.replace(/\/+$/, '')}/${encodeURIComponent(id)}`;
    return `${this.baseURL}${suffix}`;
  }

  private write(record: Tracked): void {
    const checkpoint = `${record.output}.${String(record.journal.revision).padStart(6, '0')}.json`;
    // Exclusive immutable checkpoints avoid replacing a path another process may hold.
    // A partial write remains visible and invalid; it cannot be replaced by a later success.
    fs.writeFileSync(checkpoint, JSON.stringify(record.journal), { encoding: 'utf8', flag: 'wx' });
    record.journal.revision += 1;
  }

  private newRecord(fixture: ResourceFixture): Tracked {
    const runId = process.env.QA_RUN_ID;
    const runDir = process.env.QA_RUN_DIR;
    const planPath = process.env.QA_CLEANUP_PLAN_PATH;
    if (!runId || !runDir || !planPath) throw new Error('Resource lifecycle requires an owned cleanup plan');
    const plan = JSON.parse(fs.readFileSync(planPath, 'utf8')) as CleanupPlan;
    const file = path.resolve(this.testInfo.file);
    const matching = plan.checks.filter(c => c.spec_file === file && c.fixture_id === fixture.fixture_id);
    const sourceHash = digest(fs.readFileSync(sourceFile));
    if (plan.version !== 1 || plan.run_id !== runId || matching.length !== 1
        || matching[0].source_hash !== sourceHash) throw new Error('Resource lifecycle is absent from reviewed cleanup plan');
    const token = crypto.randomUUID();
    const outputDir = path.join(path.resolve(runDir), 'cleanup', runId);
    fs.mkdirSync(outputDir, { recursive: true });
    const journal: Journal = { version: 2, revision: 0, run_id: runId, check_id: matching[0].check_id,
      fixture_id: fixture.fixture_id, test_id: this.testInfo.testId, spec_file: file,
      retry: this.testInfo.retry, resource_token: token, source_file: sourceFile, source_hash: sourceHash,
      state: 'INTENT', error_kind: null, probes: [] };
    const record = { fixture, id: null, journal, output: path.join(outputDir, token) };
    this.records.push(record);
    this.write(record); // Persist the obligation before making a mutating request.
    return record;
  }

  private resolveTokens(value: unknown, runId: string): unknown {
    if (typeof value === 'string') return value.replaceAll('{{RUN_ID}}', runId)
      .replaceAll('{{TEST_EMAIL}}', process.env.TEST_EMAIL || '')
      .replaceAll('{{TEST_PASSWORD}}', process.env.TEST_PASSWORD || '');
    if (Array.isArray(value)) return value.map(v => this.resolveTokens(v, runId));
    if (value && typeof value === 'object') return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, this.resolveTokens(v, runId)]));
    return value;
  }

  async seed(fixture: ResourceFixture): Promise<string> {
    const record = this.newRecord(fixture);
    try {
      if (!['POST', 'PUT', 'PATCH'].includes(fixture.setup_method.toUpperCase()))
        throw new Error('Unsupported resource creation method');
      const response = await this.request.fetch(this.endpoint(fixture.setup_endpoint), {
        method: fixture.setup_method,
        data: this.resolveTokens(fixture.setup_payload, `${process.env.QA_RUN_ID}-${record.journal.resource_token}`),
      });
      const status = response.status();
      let id: string | null = null;
      if (response.ok()) {
        const body = await response.json() as Record<string, unknown>;
        const value = body[fixture.id_field];
        if ((typeof value === 'string' || typeof value === 'number') && String(value).length)
          id = String(value);
      }
      record.journal.probes.push({ stage: 'creation', status, identity_hash: id ? digest(id) : null });
      record.id = id;
      if (!response.ok() || !id) throw new Error('Creation did not return an attributable resource ID');
      record.journal.state = 'CREATED';
      this.write(record);
      return id;
    } catch {
      record.journal.state = 'ERROR';
      record.journal.error_kind = 'CREATION_UNATTRIBUTED';
      this.write(record);
      throw new Error('Fixture creation is incomplete; resource obligation remains recorded');
    }
  }

  id(fixtureId: string): string {
    const record = this.records.find(r => r.fixture.fixture_id === fixtureId && r.id);
    if (!record?.id) throw new Error('No actual created resource ID');
    return record.id;
  }

  readURL(fixtureId: string): string {
    const record = this.records.find(r => r.fixture.fixture_id === fixtureId && r.id);
    if (!record?.id || !record.fixture.verification_endpoint) throw new Error('Resource read contract unavailable');
    return this.endpoint(record.fixture.verification_endpoint, record.id);
  }

  async cleanup(): Promise<void> {
    const errors: string[] = [];
    // Never pop/forget obligations, including failures and prior retry records.
    for (const record of [...this.records].reverse()) {
      if (!record.id) { errors.push('UNATTRIBUTED_RESOURCE'); continue; }
      const fixture = record.fixture;
      try {
        if (fixture.verification_endpoint) {
          const before = await this.request.get(this.endpoint(fixture.verification_endpoint, record.id));
          let hash: string | null = null;
          if (before.ok()) {
            const body = await before.json() as Record<string, unknown>;
            const observed = body[fixture.id_field];
            if (typeof observed === 'string' || typeof observed === 'number') hash = digest(String(observed));
          }
          record.journal.probes.push({ stage: 'presence', status: before.status(), identity_hash: hash });
          this.write(record);
        }
        if (!fixture.teardown_endpoint || fixture.teardown_method.toUpperCase() !== 'DELETE')
          throw new Error('Resource deletion contract unavailable');
        const deleted = await this.request.delete(this.endpoint(fixture.teardown_endpoint, record.id));
        record.journal.probes.push({ stage: 'deletion', status: deleted.status(), identity_hash: null });
        this.write(record);
        if (fixture.verification_endpoint) {
          const after = await this.request.get(this.endpoint(fixture.verification_endpoint, record.id));
          record.journal.probes.push({ stage: 'absence', status: after.status(), identity_hash: null });
          this.write(record);
        }
        record.journal.state = 'COMPLETE';
        this.write(record);
      } catch {
        record.journal.state = 'ERROR';
        record.journal.error_kind = 'CLEANUP_INCOMPLETE';
        this.write(record);
        errors.push(record.journal.error_kind);
      }
    }
    if (errors.length) throw new Error('Cleanup incomplete; inspect owned resource journals');
  }
}
