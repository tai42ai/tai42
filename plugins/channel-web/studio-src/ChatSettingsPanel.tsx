/**
 * The settings panel on a web route's drill-in: a web chat can set its own page title,
 * lifetimes, limits and accepted attachments over the installation's. The panel draws one
 * input per setting, filled with the chat's stored value; an empty input is a setting left
 * unset, which uses the installation's value. A list stored with no item accepts nothing: its
 * field says so, and a save sends it back as it is unless its input was edited.
 */
import { Field, NumberInput, type RoutePanelProps, Textarea, TextInput } from '@tai42/studio-sdk';
import { Fragment, type ReactNode } from 'react';

import {
  clearChatSettings,
  getChatSettings,
  replaceChatSettings,
  settingsPrefix,
} from './chat-settings-client';
import {
  type ChatSettings,
  chatSettings,
  SETTING_GROUPS,
  type SettingMember,
} from './chat-settings-schemas';
import { chatSettingsKey } from './keys';
import {
  type Drafts,
  GroupTitle,
  type MemberInput,
  type RouteRecord,
  RouteRecordPanel,
  SectionNote,
} from './RouteRecordPanel';

const MEMBERS = SETTING_GROUPS.flatMap(({ members }) => members);

function pathOf({ media, name }: SettingMember): string {
  return media === true ? `media.${name}` : name;
}

/** A member's draft for the settings stored (`null`: none stored). */
function draftOf(member: SettingMember, settings: ChatSettings | null): Drafts[string] {
  const value = member.media === true ? settings?.media?.[member.name] : settings?.[member.name];
  if (value === undefined) return '';
  if (!Array.isArray(value)) return String(value);
  return value.length === 0 ? null : value.join('\n');
}

/** The value a member's input holds; `undefined` for a member left unset. */
function valueOf({ control }: SettingMember, draft: Drafts[string]) {
  if (draft === null) return [];
  if (control === 'list') {
    const entries = draft
      .split('\n')
      .map((line) => line.trim())
      .filter((line) => line !== '');
    return entries.length === 0 ? undefined : entries;
  }
  if (draft === '') return undefined;
  return control === 'number' ? Number(draft) : draft;
}

/** The settings object the set inputs make: only the members with a value. */
function settingsOf(drafts: Drafts): ChatSettings | null {
  const own: Record<string, unknown> = {};
  const media: Record<string, unknown> = {};
  for (const member of MEMBERS) {
    const { [pathOf(member)]: draft = '' } = drafts;
    const value = valueOf(member, draft);
    if (value !== undefined) (member.media === true ? media : own)[member.name] = value;
  }
  if (Object.keys(media).length > 0) own.media = media;
  return Object.keys(own).length === 0 ? null : chatSettings.parse(own);
}

/** What a member's field says under its label. */
function hint({ description }: SettingMember, { storedEmpty }: MemberInput): ReactNode {
  if (!storedEmpty) return description;
  return (
    <>
      {description} <span style={{ display: 'block' }}>None accepted</span>
    </>
  );
}

function control(kind: SettingMember['control'], { value, edit }: MemberInput): ReactNode {
  const wiring = {
    value,
    onChange: (event: { readonly target: { readonly value: string } }) => {
      edit(event.target.value);
    },
  };
  if (kind === 'number') return <NumberInput min={1} step={1} {...wiring} />;
  return kind === 'list' ? <Textarea {...wiring} /> : <TextInput {...wiring} />;
}

const SETTINGS: RouteRecord<ChatSettings> = {
  prefix: settingsPrefix,
  queryKey: chatSettingsKey,
  read: getChatSettings,
  replace: replaceChatSettings,
  clear: clearChatSettings,
  memberPaths: new Set(MEMBERS.map(pathOf)),
  draftsOf: (settings) =>
    Object.fromEntries(MEMBERS.map((member) => [pathOf(member), draftOf(member, settings)])),
  recordOf: settingsOf,
  title: 'Settings',
  unavailable:
    "The web channel's routes are not mounted on this deployment, so a chat's settings cannot be read or changed here. Load the web channel to manage them.",
  noneStored: "No settings of its own are set for this chat, so the installation's values apply.",
  clearing: "This chat will use the installation's values again.",
  inputs: (input) => (
    <>
      <SectionNote>A field left empty uses the installation&apos;s value.</SectionNote>
      {SETTING_GROUPS.map(({ title, members }) => (
        <Fragment key={title}>
          <GroupTitle>{title}</GroupTitle>
          {members.map((member) => {
            const path = pathOf(member);
            const drawn = input(path);
            return (
              <Field
                key={path}
                label={member.label}
                description={hint(member, drawn)}
                {...(drawn.error === undefined ? {} : { error: drawn.error })}
              >
                {control(member.control, drawn)}
              </Field>
            );
          })}
        </Fragment>
      ))}
    </>
  ),
};

export function ChatSettingsPanel({ route }: RoutePanelProps): ReactNode {
  return <RouteRecordPanel record={SETTINGS} identity={route.our_identity} />;
}
