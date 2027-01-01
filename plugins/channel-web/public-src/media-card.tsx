/**
 * The inline widget for one agent-sent rich card: markdown text, a media header,
 * inline media (image/document/video/audio/link), a flat option list (reply chips
 * + link actions) OR a sectioned reply list, a location map-pin, and a muted footer.
 *
 * SAFETY: the text is rendered through the SDK's `Markdown`, which builds React
 * elements and text children only — no `dangerouslySetInnerHTML`, no raw-HTML
 * passthrough. Every media `src`, link `href`, and option/section label is a value
 * the stream reducer has already proven well-formed and scheme-appropriate; a
 * caption/description/label is set as a text attribute or a text child, so a value
 * carrying markup renders as TEXT and never as DOM. A link ACTION opens through the
 * SDK's `Button` link form, which re-vets the URL (an absolute `http(s)` opens in a
 * new tab with `rel="noopener noreferrer external"`; anything else neutralizes to
 * inert text) — a second XSS pin over the reducer's own check. The location pin
 * links to OpenStreetMap by a URL built from the numeric coordinates alone — no
 * external tiles, so nothing is fetched cross-origin under the page's CSP.
 *
 * A reply tap sends the chip's own text as a regular visitor message through the
 * composer's send door, carrying the option's authored id (when set) so the target
 * reads WHICH option was chosen. A link tap opens the URL and submits nothing. The
 * controls carry no per-tap claimed or settled state, so they stay tappable across
 * every backlog replay — except when the page is `locked` (an ended session), where
 * the reply controls go inert, since no message can land. A link action stays
 * openable even then: it sends nothing, so an ended session does not disable it.
 */
import { Button, ExternalLinkIcon, Markdown } from '@tai42/studio-sdk';
import type { ReactElement, ReactNode } from 'react';

import { servedMediaSrc } from '@/api';
import type {
  CardOption,
  ChatItem,
  LocationPoint,
  MediaItem,
  OptionSection,
  ReplyOption,
} from '@/transcript-model';

/** The transcript item this card renders. */
export type MediaCardItem = Extract<ChatItem, { kind: 'media' }>;

/** The accessible name of the flat reply-option group when the send set none. */
const SUGGESTED_REPLIES_LABEL = 'Suggested replies';

/** Sends one reply's text as a regular visitor message — the same send door the
 * composer uses. `replyId` rides the send as the tapped option's authored id when
 * present, so the target reads which option was chosen (`params.reply_id`). */
export type SendReply = (text: string, replyId?: string | null) => void;

export interface MediaCardProps {
  readonly item: MediaCardItem;
  readonly onSend: SendReply;
  /** The whole page is out of action (an ended session) — the reply controls go
   * inert (a link action still opens; it sends nothing). */
  readonly locked: boolean;
}

export function MediaCard({ item, onSend, locked }: MediaCardProps): ReactElement {
  return (
    <div className="tcw-row tcw-row--out tcw-row--start">
      <div className="tcw-media" dir="auto">
        {item.header !== null ? <MediaElement element={item.header} /> : null}
        {item.text !== '' ? <Markdown markdown={item.text} className="tcw-prose" /> : null}
        {item.media !== null ? <MediaItems media={item.media} /> : null}
        {item.location !== null ? <LocationPin location={item.location} /> : null}
        {item.options !== null ? (
          <CardOptions
            options={item.options}
            groupLabel={item.wording?.choice?.groupLabel ?? SUGGESTED_REPLIES_LABEL}
            onSend={onSend}
            locked={locked}
          />
        ) : null}
        {item.sections !== null ? (
          <CardSections sections={item.sections} onSend={onSend} locked={locked} />
        ) : null}
        {item.footer !== null ? <p className="tcw-media-footer">{item.footer}</p> : null}
      </div>
    </div>
  );
}

/** The list of attachments on a card or a question — media in order. Shared by the
 * media card, the question card and the form card so a question's/form's media
 * renders identically to a card's; every url is pre-vetted by the stream reducer. */
export function MediaItems({ media }: { readonly media: readonly MediaItem[] }): ReactElement {
  return (
    <div className="tcw-media-items" dir="auto">
      {media.map((element, index) => (
        <MediaElement key={`${element.kind}-${String(index)}-${element.url}`} element={element} />
      ))}
    </div>
  );
}

/** One attachment, rendered by kind. An image is an inline picture, a document a
 * download card, a video/audio a native player, a link a safe outbound anchor. All
 * URLs are pre-vetted by the reducer (an https file source or the platform's served
 * reference, an http(s) link). */
function MediaElement({ element }: { readonly element: MediaItem }): ReactElement {
  const address = servedMediaSrc(element.url);
  if (element.kind === 'image') {
    return (
      <CaptionedFigure caption={element.caption}>
        <img className="tcw-media-image" src={address} alt={element.caption ?? ''} loading="lazy" />
      </CaptionedFigure>
    );
  }
  if (element.kind === 'video') {
    return (
      <CaptionedFigure caption={element.caption}>
        {/* An agent-sent clip carries no <track>; its optional text caption renders
            as the figcaption label below. */}
        {/* eslint-disable-next-line jsx-a11y/media-has-caption -- agent video has no caption track; a text figcaption is rendered below */}
        <video className="tcw-media-video" src={address} controls preload="metadata" />
      </CaptionedFigure>
    );
  }
  if (element.kind === 'audio') {
    return (
      <CaptionedFigure caption={element.caption}>
        {/* eslint-disable-next-line jsx-a11y/media-has-caption -- agent audio has no caption track; a text figcaption is rendered below */}
        <audio className="tcw-media-audio" src={address} controls preload="metadata" />
      </CaptionedFigure>
    );
  }
  if (element.kind === 'document') {
    return <DocumentCard element={element} address={address} />;
  }
  return (
    <a className="tcw-media-link" href={address} target="_blank" rel="noreferrer noopener">
      {element.caption ?? element.url}
    </a>
  );
}

/** A picture or a player with the sender's caption under it. */
function CaptionedFigure({
  caption,
  children,
}: {
  readonly caption: string | null;
  readonly children: ReactNode;
}): ReactElement {
  return (
    <figure className="tcw-media-figure">
      {children}
      {caption !== null ? <figcaption className="tcw-media-caption">{caption}</figcaption> : null}
    </figure>
  );
}

/** A document as a download card: the suggested filename (or its caption, or the
 * URL) as the label, the caption as a secondary line, and a download affordance.
 * The anchor carries `download` so a same-origin file saves rather than navigates;
 * a cross-origin server still decides via its own `Content-Disposition`, and the
 * link opens in a new tab as the fallback. */
function DocumentCard({
  element,
  address,
}: {
  readonly element: MediaItem;
  readonly address: string;
}): ReactElement {
  const name = element.filename ?? element.caption ?? element.url;
  // An empty url is a preview of a file not yet served (the visitor's own bubble
  // before its durable frame lands): there is nothing to open yet, so the card is a
  // plain chip rather than a link that would open the page itself.
  const pending = element.url === '';
  const body = (
    <>
      <span className="tcw-doc-icon" aria-hidden="true">
        <ExternalLinkIcon />
      </span>
      <span className="tcw-doc-body">
        <span className="tcw-doc-name">{name}</span>
        {element.caption !== null && element.caption !== name ? (
          <span className="tcw-doc-caption">{element.caption}</span>
        ) : null}
        {pending ? null : <span className="tcw-doc-hint">Download</span>}
      </span>
    </>
  );
  if (pending) return <span className="tcw-doc-card tcw-doc-card--pending">{body}</span>;
  return (
    <a
      className="tcw-doc-card"
      href={address}
      target="_blank"
      rel="noreferrer noopener"
      download={element.filename ?? undefined}
    >
      {body}
    </a>
  );
}

/** The flat option list: reply chips (a tap submits their text) interleaved with
 * link actions (a tap opens their url), in wire order. */
function CardOptions({
  options,
  groupLabel,
  onSend,
  locked,
}: {
  readonly options: readonly CardOption[];
  readonly groupLabel: string;
  readonly onSend: SendReply;
  readonly locked: boolean;
}): ReactElement {
  return (
    <div className="tcw-buttons" role="group" aria-label={groupLabel}>
      {options.map((option, index) =>
        option.kind === 'link' ? (
          <LinkAction key={`link-${String(index)}-${option.url}`} option={option} />
        ) : (
          <ReplyChip
            key={`reply-${String(index)}-${option.text}`}
            option={option}
            onSend={onSend}
            locked={locked}
          />
        ),
      )}
    </div>
  );
}

/** The sectioned alternative: each titled group renders its header and its reply
 * rows (rows only — a link is a button, never a list row). */
function CardSections({
  sections,
  onSend,
  locked,
}: {
  readonly sections: readonly OptionSection[];
  readonly onSend: SendReply;
  readonly locked: boolean;
}): ReactElement {
  return (
    <div className="tcw-media-sections">
      {sections.map((section, index) => (
        <div className="tcw-media-section" key={`section-${String(index)}-${section.title}`}>
          <p className="tcw-section-title">{section.title}</p>
          <div className="tcw-buttons" role="group" aria-label={section.title}>
            {section.rows.map((row, rowIndex) => (
              <ReplyChip
                key={`row-${String(rowIndex)}-${row.text}`}
                option={row}
                onSend={onSend}
                locked={locked}
              />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

/** One reply chip. A tap sends the reply's text (and its authored id, when set).
 * A description renders as a secondary line beneath the text. */
function ReplyChip({
  option,
  onSend,
  locked,
}: {
  readonly option: ReplyOption;
  readonly onSend: SendReply;
  readonly locked: boolean;
}): ReactElement {
  return (
    <Button
      type="button"
      variant="secondary"
      className="tcw-reply-chip"
      disabled={locked}
      onClick={() => {
        onSend(option.text, option.id);
      }}
    >
      {option.description !== null ? (
        <span className="tcw-chip-stack">
          <span className="tcw-chip-text">{option.text}</span>
          <span className="tcw-chip-desc">{option.description}</span>
        </span>
      ) : (
        option.text
      )}
    </Button>
  );
}

/** One link action: a button-styled anchor that opens the URL in a new tab. The
 * SDK's `Button` link form re-vets the URL and pins `rel="noopener noreferrer
 * external"` on it; an unusable URL neutralizes to inert text. Visually distinct
 * from a reply chip (the external-link icon and its own class). */
function LinkAction({
  option,
}: {
  readonly option: Extract<CardOption, { kind: 'link' }>;
}): ReactElement {
  return (
    <Button href={option.url} target="_blank" variant="ghost" className="tcw-link-option">
      <ExternalLinkIcon aria-hidden="true" />
      {option.label}
    </Button>
  );
}

/** A shared location as a map-pin element: the name/address (or the coordinates)
 * as readable text, and a "View on map" link to OpenStreetMap built from the
 * numeric coordinates alone — no external tiles, so the page's CSP fetches
 * nothing cross-origin. Shared by the media card and the form card. */
export function LocationPin({ location }: { readonly location: LocationPoint }): ReactElement {
  const coords = `${location.latitude.toFixed(5)}, ${location.longitude.toFixed(5)}`;
  const latitude = String(location.latitude);
  const longitude = String(location.longitude);
  const mapUrl =
    `https://www.openstreetmap.org/?mlat=${latitude}&mlon=${longitude}` +
    `#map=16/${latitude}/${longitude}`;
  return (
    <div className="tcw-location">
      <span className="tcw-location-pin" aria-hidden="true">
        📍
      </span>
      <div className="tcw-location-body">
        {location.name !== null ? <span className="tcw-location-name">{location.name}</span> : null}
        {location.address !== null ? (
          <span className="tcw-location-address">{location.address}</span>
        ) : null}
        <span className="tcw-location-coords">{coords}</span>
        <a className="tcw-location-link" href={mapUrl} target="_blank" rel="noreferrer noopener">
          View on map
        </a>
      </div>
    </div>
  );
}
