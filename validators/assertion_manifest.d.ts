export interface AssertionEntry {
  matcher: string;
  start: { line: number; column: number };
  end: { line: number; column: number };
  awaited: boolean;
  meaningful: boolean;
  provenance: string | null;
  poll: boolean;
  await_start: { line: number; column: number } | null;
}
export interface AssertionManifest {
  version: number;
  source_hash: string;
  quality_passed: boolean;
  tests: Array<{ line: number; end_line: number; title: string | null; exclusive: boolean; skipped: boolean; assertions: AssertionEntry[] }>;
}
export function buildAssertionManifest(source: string): AssertionManifest;
