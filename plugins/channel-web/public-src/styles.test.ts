// @vitest-environment node
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { describe, expect, it } from 'vitest';

/**
 * The chat page owns the whole document and picks its theme from the OS
 * preference alone (it never stamps `data-theme`). These assertions guard the
 * two things that keep native controls legible in the dark theme, neither of
 * which jsdom can compute (the vitest env runs with `css: false`): the page
 * pins `color-scheme` to the dark scheme so native control internals (number
 * spinners, the composer's resize grip, autofill, scrollbars) follow the tokens,
 * and its own native control paints from the `--tai-*` surface tokens rather
 * than a colour of its own. The later ones guard the layout that makes the page's
 * buttons and fields share their edges.
 */
const css = readFileSync(resolve(process.cwd(), 'public-src/styles.css'), 'utf8');

/** Collapse whitespace so a declaration matches regardless of source wrapping. */
const flat = css.replace(/\s+/g, ' ');

describe('the chat page stylesheet', () => {
  it('pins color-scheme to dark for the OS dark preference', () => {
    // The `data-theme`-less page inherits only the design system's
    // `prefers-color-scheme` token swap, which never touches `color-scheme`; the
    // page must pin it itself so native chrome renders on the dark scheme.
    expect(flat).toMatch(
      /@media \(prefers-color-scheme: dark\) \{ :root:not\(\[data-theme='light'\]\) \{ color-scheme: dark; \}/,
    );
  });

  it('styles the unavailable notice from the muted-foreground token so it reads in both themes', () => {
    // The token swaps with the theme, so binding the notice to it is what keeps the
    // placeholder legible under the dark preference without a hard-coded colour.
    const notice = /\.tcw-unavailable \{[^}]*\}/.exec(css)?.[0] ?? '';
    expect(notice).toMatch(/color: var\(--tai-color-text-muted\)/);
  });

  it('lays every button group and chip row out as a grid of equal columns', () => {
    const chips = '\\.tcw-form-page \\.tai-row:has\\(> \\.tai-chip\\)';
    expect(flat).toMatch(
      new RegExp(
        `\\.tcw-buttons, ${chips} \\{ display: grid; grid-template-columns: minmax\\(0, 1fr\\);`,
      ),
    );
    expect(flat).toMatch(/\.tcw-buttons--row \{[^}]*grid-auto-columns: minmax\(0, 1fr\);/);
    expect(flat).toMatch(
      new RegExp(`${chips} \\{ grid-template-columns: repeat\\(2, minmax\\(0, 1fr\\)\\);`),
    );
  });

  it('rests the message field at the height of the buttons beside it, on touch too', () => {
    const field = String.raw`\.tcw-composer-input:not\(:disabled\) \{`;
    expect(flat).toMatch(
      new RegExp(`${field} --tcw-line-height: var\\(--tai-control-height\\);[^}]*min-height`),
    );
    expect(flat).toMatch(
      new RegExp(
        `@media \\(pointer: coarse\\) \\{.*?${field} --tcw-line-height: var\\(--tai-control-height-coarse\\);`,
      ),
    );
  });

  it('keeps the attachments inside the composer however long a file name is', () => {
    expect(flat).toMatch(/\.tcw-compose-tray \{[^}]*min-width: 0;/);
  });

  it('gives fields that share a row the same lines, their controls on one of them', () => {
    expect(flat).toMatch(/\.tai-row:has\(> div > \.tai-field\) \{ display: grid;/);
    expect(flat).toMatch(
      /\.tai-row > div > \.tai-field:first-child \{ display: grid; grid-row: 1 \/ span 8; grid-template-rows: subgrid;/,
    );
    expect(flat).toMatch(
      /\.tai-field-label \+ :not\(\.tai-field-hint\), [^{]*\.tai-field-label \+ \.tai-field-hint \+ \* \{ grid-row: 3; \}/,
    );
  });

  it("puts a list item's Remove button on the line of the control", () => {
    expect(flat).toContain('> div:has(> .tai-field) + .tai-btn { grid-area: 3 / 2;');
    expect(flat).toContain('> .tai-field + div:has(> .tai-field) + .tai-btn { grid-column: 3; }');
  });

  it('breaks a button between its words, never inside one', () => {
    expect(flat).toMatch(
      /\} (\/\*[^/]*\*\/ )?\.tai-btn \{ min-width: auto;[^}]*overflow-wrap: break-word;/,
    );
  });

  it("sizes a reaction's buttons after the rule every button shares, so their touch width holds", () => {
    const shared = flat.indexOf('.tai-btn { min-width: auto;');
    expect(shared).toBeGreaterThan(-1);
    expect(flat.indexOf('.tcw-react { min-height')).toBeGreaterThan(shared);
  });
});
