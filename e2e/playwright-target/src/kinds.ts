import type { Target } from './target.js';

/** The kinds a target reports as on, each mapped to its lowercased plugin + detail text. */
export type Kinds = ReadonlyMap<string, string>;

interface KindRow {
  kind: string;
  state: string;
  plugin: string | null;
  detail: string | null;
}

/** Asks `target` which kinds it has on. */
export async function fetchKinds(target: Target): Promise<Kinds> {
  const url = `${target.url}/api/system/kinds`;
  const response = await fetch(url, {
    headers: target.key ? { authorization: `Bearer ${target.key}` } : {},
  });
  if (response.status === 401 || response.status === 403) {
    throw new Error(
      `the e2e target refused ${url} (${String(response.status)}): set the login key in $${target.keyEnv}`,
    );
  }
  if (!response.ok) {
    throw new Error(`the e2e target answered ${url} with ${String(response.status)}`);
  }
  const { data } = (await response.json()) as { data: KindRow[] };
  return new Map(
    data
      .filter((row) => row.state !== 'off')
      .map((row) => [row.kind, `${row.plugin ?? ''} ${row.detail ?? ''}`.toLowerCase()]),
  );
}
