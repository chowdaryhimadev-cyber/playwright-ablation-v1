export interface SourceClosure { files: Record<string, string>; }
export function inspectSourceClosure(entry: string): SourceClosure;
