/**
 * How a panel reads a door's failure. The host's api error is recognised by name, as the SDK
 * recognises the api-client's errors across the bundle boundary.
 */
function hasStatus(error: unknown, status: number): error is Error {
  return (
    error instanceof Error &&
    error.name === 'ApiError' &&
    (error as Error & { status?: unknown }).status === status
  );
}

/** The door's answer; `null` where it answers 404. Every other failure propagates. */
export async function nullWhereNotFound<T>(answer: Promise<T>): Promise<T | null> {
  try {
    return await answer;
  } catch (error) {
    if (hasStatus(error, 404)) return null;
    throw error;
  }
}

const REFUSED_BODY = 'invalid request body: ';

/** Each member a refused save names, with the door's reason, when the door's text
 *  (`invalid request body: <member path>: <reason>; …`) names only `memberPaths`, the
 *  members an input edits; `null` for any other failure, a refusal at a path no input edits
 *  included. A reason may itself hold `; `, so the text splits only before a member path. */
export function memberRefusals(
  error: unknown,
  memberPaths: ReadonlySet<string>,
): Record<string, string> | null {
  if (!hasStatus(error, 422) || !error.message.startsWith(REFUSED_BODY)) return null;
  const refusals = error.message.slice(REFUSED_BODY.length);
  const starts = [...refusals.matchAll(/(?:^|; )([a-z_]+(?:\.[a-z_]+)*): /g)].map((found) => ({
    path: found[1] ?? '',
    at: found.index,
    reasonAt: found.index + found[0].length,
  }));
  if (starts[0]?.at !== 0 || starts.some(({ path }) => !memberPaths.has(path))) return null;
  const errors: Record<string, string> = {};
  starts.forEach(({ path, reasonAt }, n) => {
    errors[path] = refusals.slice(reasonAt, starts[n + 1]?.at);
  });
  return errors;
}
