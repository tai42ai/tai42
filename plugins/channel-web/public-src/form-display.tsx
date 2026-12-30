/**
 * The display-only parts of a form page: a display block (a heading, body text, an image,
 * or a data slot) and a review step's generic readback of entered values. Neither is an
 * input control — a display block draws in its place among a page's fields; the readback
 * draws after a review page's display blocks.
 *
 * UNTRUSTED PAYLOADS: a block's `text`/`alt` renders only as React-escaped text; an image
 * `src` — the block's own or a reaction's value for its slot — is set as an attribute only
 * after the parser has vetted it (an absolute `https` URL or the same-origin served-media
 * reference — the SAME gate the chat's media cards ride on: the frame parser for the block,
 * the update parser for a reaction), with the page CSP's `img-src` as the backstop.
 */
import type { JsonSchema } from '@tai42/studio-sdk';
import {
  fieldDrawingOrder,
  formatReadbackValue,
  isFieldVisible,
  slotValueText,
} from '@tai42/studio-sdk';
import type { ReactElement } from 'react';

import { servedMediaSrc } from '@/api';
import { isRecord } from '@/guards';
import type { DisplayBlock, DisplayText, FieldWording } from '@/transcript-model';

/** An image display block: the reaction's source for its slot when one arrived (`null`
 * clears it), else the block's own; with no source it degrades to its alt text. */
function renderDisplayImage(
  block: DisplayBlock,
  reactionSource: string | null | undefined,
): ReactElement | null {
  const alt = block.alt !== null && block.alt.trim() !== '' ? block.alt : undefined;
  // Both sources were vetted by a parser (an absolute https URL or the same-origin
  // served-media reference), so it is drawn without re-checking; the page CSP's
  // `img-src` gate is the backstop. No source degrades to the alt text as body,
  // never a broken image.
  const src = reactionSource === undefined ? block.src : reactionSource;
  if (src !== null) {
    return (
      <img
        className="tcw-form-display-image"
        src={servedMediaSrc(src)}
        alt={alt ?? ''}
        data-testid={block.slot !== null ? `form-slot-${block.slot}` : undefined}
      />
    );
  }
  return alt !== undefined ? <p className="tcw-form-display-body">{alt}</p> : null;
}

/** One display block: an image (its slot's reaction source, else its own), or a
 * heading/body whose text is its slot's current value (when it names one) or its static
 * `text`. An empty text block renders nothing. */
export function DisplayBlockView({
  block,
  slots,
  imageSources,
}: {
  readonly block: DisplayBlock;
  readonly slots: Readonly<Record<string, DisplayText>>;
  readonly imageSources: ReadonlyMap<string, string | null>;
}): ReactElement | null {
  if (block.kind === 'image')
    return renderDisplayImage(
      block,
      block.slot !== null ? imageSources.get(block.slot) : undefined,
    );
  const slotText = block.slot !== null ? slotValueText(slots[block.slot]) : undefined;
  const text = slotText ?? block.text ?? '';
  if (text === '') return null;
  const className = block.kind === 'heading' ? 'tcw-form-display-heading' : 'tcw-form-display-body';
  return (
    <p
      className={className}
      data-testid={block.slot !== null ? `form-slot-${block.slot}` : undefined}
    >
      {text}
    </p>
  );
}

/**
 * A review step's generic readback: each VISIBLE top-level field's label and the value
 * entered for it, in drawing order (each `timeOf` time right after its date). A field its
 * `visibleWhen` predicate or a hidden controller hides is absent, as it is from the answer the
 * consumer receives.
 */
export function ReviewReadback({
  schema,
  value,
  fieldWording,
}: {
  readonly schema: JsonSchema;
  readonly value: Readonly<Record<string, unknown>>;
  readonly fieldWording: Readonly<Record<string, FieldWording>>;
}): ReactElement | null {
  const properties = isRecord(schema.properties) ? schema.properties : {};
  const rows = fieldDrawingOrder(Object.keys(properties), properties)
    .map((name) => [name, properties[name]] as const)
    .filter(
      (row): row is readonly [string, JsonSchema] =>
        isRecord(row[1]) && isFieldVisible(row[0], properties, value),
    );
  if (rows.length === 0) return null;
  return (
    <dl className="tcw-form-review" data-testid="form-review">
      {rows.map(([name, prop]) => (
        <div key={name} className="tcw-form-review-row">
          <dt className="tcw-form-review-term">
            {isRecord(prop) && typeof prop.title === 'string' ? prop.title : name}
          </dt>
          <dd className="tcw-form-review-value">
            {formatReadbackValue(value[name], fieldWording[name], prop)}
          </dd>
        </div>
      ))}
    </dl>
  );
}
