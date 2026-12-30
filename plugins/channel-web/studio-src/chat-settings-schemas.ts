/**
 * A web chat's own settings, as the three settings doors answer them. The settings are
 * keyed by the route's `our_identity`; `media` groups what the chat accepts as an
 * attachment. Only the members a chat set are present; every member left out uses the
 * installation's value.
 *
 * The catalogue below names every member with its label, what it covers and its control,
 * in the order the panel draws them.
 */
import { z } from 'zod';

const mediaSettings = z.object({
  max_image_bytes: z.number().optional(),
  max_audio_bytes: z.number().optional(),
  max_video_bytes: z.number().optional(),
  max_document_bytes: z.number().optional(),
  image_mime_allowlist: z.array(z.string()).optional(),
  audio_mime_allowlist: z.array(z.string()).optional(),
  video_mime_allowlist: z.array(z.string()).optional(),
  document_mime_allowlist: z.array(z.string()).optional(),
  document_none_sniff_mime_allowlist: z.array(z.string()).optional(),
});

/** A chat's own settings as the read and replace doors answer them: only the set members. */
export const chatSettings = z.object({
  page_title: z.string().optional(),
  session_ttl_seconds: z.number().optional(),
  transcript_ttl_seconds: z.number().optional(),
  transcript_max_entries: z.number().optional(),
  max_answer_retries: z.number().optional(),
  max_attachments_per_message: z.number().optional(),
  media: mediaSettings.optional(),
});
export type ChatSettings = z.infer<typeof chatSettings>;

/** The settings after a clear. */
export const chatSettingsCleared = z.object({ status: z.literal('cleared') });

/** Where a member sits in the settings object: one of its own, or one of its `media`. */
type MemberPlace =
  | { readonly media?: undefined; readonly name: Exclude<keyof ChatSettings, 'media'> }
  | { readonly media: true; readonly name: keyof z.infer<typeof mediaSettings> };

export type SettingMember = MemberPlace & {
  readonly label: string;
  readonly description: string;
  /** `list`: one entry per line. */
  readonly control: 'text' | 'number' | 'list';
};

const LARGER_REFUSED = 'A larger file is refused.';
const TYPE_LIST = 'Accepted MIME types, one per line. Replaces the whole list.';

/** Every setting a chat may set, in the panel's groups. */
export const SETTING_GROUPS: readonly {
  readonly title: string;
  readonly members: readonly SettingMember[];
}[] = [
  {
    title: 'Chat',
    members: [
      {
        name: 'page_title',
        label: 'Page title',
        description: 'Title of the chat page, shown to visitors.',
        control: 'text',
      },
      {
        name: 'session_ttl_seconds',
        label: 'Session life (seconds)',
        description:
          "How long a visitor's session lives; renewed each time the visitor comes back.",
        control: 'number',
      },
      {
        name: 'transcript_ttl_seconds',
        label: 'Transcript life (seconds)',
        description: 'How long a transcript lives after its last new entry.',
        control: 'number',
      },
      {
        name: 'transcript_max_entries',
        label: 'Transcript entries',
        description: 'Most entries the replay transcript keeps; older ones are dropped.',
        control: 'number',
      },
      {
        name: 'max_answer_retries',
        label: 'Answer retries',
        description:
          'Times a visitor may answer one question again after an answer was refused, failed or lost.',
        control: 'number',
      },
    ],
  },
  {
    title: 'Attachments',
    members: [
      {
        name: 'max_attachments_per_message',
        label: 'Attachments per message',
        description: 'Most attachments one visitor message may carry.',
        control: 'number',
      },
      {
        media: true,
        name: 'max_image_bytes',
        label: 'Largest image (bytes)',
        description: LARGER_REFUSED,
        control: 'number',
      },
      {
        media: true,
        name: 'max_audio_bytes',
        label: 'Largest audio file (bytes)',
        description: LARGER_REFUSED,
        control: 'number',
      },
      {
        media: true,
        name: 'max_video_bytes',
        label: 'Largest video (bytes)',
        description: LARGER_REFUSED,
        control: 'number',
      },
      {
        media: true,
        name: 'max_document_bytes',
        label: 'Largest document (bytes)',
        description: LARGER_REFUSED,
        control: 'number',
      },
      {
        media: true,
        name: 'image_mime_allowlist',
        label: 'Image types',
        description: `${TYPE_LIST} Never add active content such as SVG.`,
        control: 'list',
      },
      {
        media: true,
        name: 'audio_mime_allowlist',
        label: 'Audio types',
        description: TYPE_LIST,
        control: 'list',
      },
      {
        media: true,
        name: 'video_mime_allowlist',
        label: 'Video types',
        description: TYPE_LIST,
        control: 'list',
      },
      {
        media: true,
        name: 'document_mime_allowlist',
        label: 'Document types',
        description: `${TYPE_LIST} Never add active content such as HTML or XML.`,
        control: 'list',
      },
      {
        media: true,
        name: 'document_none_sniff_mime_allowlist',
        label: 'Document types accepted unidentified',
        description:
          'Accepted even when the content cannot identify the type, such as plain text. Each must also be on the document list.',
        control: 'list',
      },
    ],
  },
];
