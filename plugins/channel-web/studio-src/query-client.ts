/**
 * A route panel section's query cache. The host's cache is not shared across the plugin
 * boundary, so each section builds its own with the host's rule: nothing retries, so a
 * failure shows at once. A 401 needs no rule here: the host's API client ends the sign-in
 * on it, for any call made through `useApi()`.
 */
import { QueryClient } from '@tanstack/react-query';

export function panelQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}
