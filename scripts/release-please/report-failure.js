/**
 * Prints an error that ends the script and sets its exit code.
 *
 * @param {unknown} error
 */
export function reportFailure(error) {
  console.error((error instanceof Error && error.stack) || String(error));
  process.exitCode = 1;
}
