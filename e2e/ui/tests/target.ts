import { fileURLToPath } from 'node:url';

import { resolveTarget } from '@tai42/e2e-playwright-target';

/** The directory of the target files `TAI_E2E_TARGET` names. */
export const TARGETS_DIR = fileURLToPath(new URL('../../targets/', import.meta.url));

/** The target this run drives, or `undefined` when the suite builds its own stack. */
export const TARGET = resolveTarget(TARGETS_DIR);
