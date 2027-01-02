// A script's one exchange: a JSON request on stdin, its JSON answer on stdout. An
// error goes to stderr with exit code 1.

import { reportFailure } from './report-failure.js';

/** @returns {Promise<string>} */
function readStdin() {
  return new Promise((resolve, reject) => {
    /** @type {Buffer[]} */
    const chunks = [];
    process.stdin.on('data', (chunk) => chunks.push(chunk));
    process.stdin.on('end', () => {
      resolve(Buffer.concat(chunks).toString('utf8'));
    });
    process.stdin.on('error', reject);
  });
}

/**
 * @template Request
 * @param {(request: Request) => Promise<object>} answer
 */
export async function answerRequest(answer) {
  try {
    const result = await answer(JSON.parse(await readStdin()));
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch (error) {
    reportFailure(error);
  }
}
