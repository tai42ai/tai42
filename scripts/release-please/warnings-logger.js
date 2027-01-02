const dropped = () => undefined;

/** @type {(...args: unknown[]) => void} */
const toStderr = (...args) => {
  console.error('release-please:', ...args);
};

/**
 * release-please logs progress at info and debug; warnings go to stderr so they
 * show in the job log, the rest is dropped.
 *
 * @type {import('release-please').Logger}
 */
export const warningsLogger = {
  error: toStderr,
  warn: toStderr,
  info: dropped,
  debug: dropped,
  trace: dropped,
};
