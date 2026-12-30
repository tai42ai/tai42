/**
 * The words panel on a web route's drill-in: a web route can set its own words for the
 * chat page's refusal pages (`page`) and for the sentences the chat widget draws when a
 * request is refused (`transport`). The panel draws one input per member, filled with the
 * route's stored words; an empty input is a member left unset, which draws the built-in
 * English.
 */
import { Field, type RoutePanelProps, TextInput } from '@tai42/studio-sdk';
import type { ReactNode } from 'react';

import { wordsKey } from './keys';
import {
  type Drafts,
  GroupTitle,
  type MemberInput,
  type RouteRecord,
  RouteRecordPanel,
  SectionNote,
} from './RouteRecordPanel';
import { clearWords, getWords, replaceWords, wordsPrefix } from './words-client';
import {
  PAGE_MEMBERS,
  type PageMember,
  type RefusalPageWords,
  TRANSPORT_MEMBERS,
  type TransportMember,
  type WebWords,
} from './words-schemas';

function headingPath(member: PageMember): string {
  return `page.${member}.heading`;
}

function textPath(member: PageMember): string {
  return `page.${member}.text`;
}

function transportPath(member: TransportMember): string {
  return `transport.${member}`;
}

/** Every member path an input edits. */
const MEMBER_PATHS: ReadonlySet<string> = new Set([
  ...PAGE_MEMBERS.flatMap(({ name }) => [headingPath(name), textPath(name)]),
  ...TRANSPORT_MEMBERS.map(({ name }) => transportPath(name)),
]);

/** The inputs' values for stored words (`null`: none stored). */
function draftsOf(words: WebWords | null): Drafts {
  const drafts: Record<string, string> = {};
  for (const { name } of PAGE_MEMBERS) {
    const page = words?.page?.[name];
    drafts[headingPath(name)] = page?.heading ?? '';
    drafts[textPath(name)] = page?.text ?? '';
  }
  for (const { name } of TRANSPORT_MEMBERS) {
    drafts[transportPath(name)] = words?.transport?.[name] ?? '';
  }
  return drafts;
}

/** The words object the set inputs make: only the members with a value. */
function wordsOf(drafts: Drafts): WebWords | null {
  const page: Partial<Record<PageMember, RefusalPageWords>> = {};
  for (const { name } of PAGE_MEMBERS) {
    const heading = drafts[headingPath(name)] ?? '';
    const text = drafts[textPath(name)] ?? '';
    if (heading === '' && text === '') continue;
    page[name] = { ...(heading === '' ? {} : { heading }), ...(text === '' ? {} : { text }) };
  }
  const transport: Partial<Record<TransportMember, string>> = {};
  for (const { name } of TRANSPORT_MEMBERS) {
    const sentence = drafts[transportPath(name)] ?? '';
    if (sentence !== '') transport[name] = sentence;
  }
  const pages = Object.keys(page).length;
  const sentences = Object.keys(transport).length;
  if (pages + sentences === 0) return null;
  return { ...(pages === 0 ? {} : { page }), ...(sentences === 0 ? {} : { transport }) };
}

function WordInput({
  label,
  description,
  value,
  error,
  edit,
}: MemberInput & { readonly label: string; readonly description?: string }): ReactNode {
  return (
    <Field
      label={label}
      {...(description === undefined ? {} : { description })}
      {...(error === undefined ? {} : { error })}
    >
      <TextInput
        value={value}
        onChange={(event) => {
          edit(event.target.value);
        }}
      />
    </Field>
  );
}

const WORDS: RouteRecord<WebWords> = {
  prefix: wordsPrefix,
  queryKey: wordsKey,
  read: getWords,
  replace: replaceWords,
  clear: clearWords,
  memberPaths: MEMBER_PATHS,
  draftsOf,
  recordOf: wordsOf,
  title: 'Words',
  unavailable:
    "The web channel's routes are not mounted on this deployment, so a route's words cannot be read or changed here. Load the web channel to manage them.",
  noneStored:
    'No words are set for this route, so every page and sentence draws the built-in English.',
  clearing: 'Every page and sentence of this route will draw the built-in English again.',
  inputs: (input) => (
    <>
      <GroupTitle>Refusal pages</GroupTitle>
      <SectionNote>
        The pages the chat link serves in place of the chat when it refuses a visit.
      </SectionNote>
      {PAGE_MEMBERS.map(({ name, label, description }) => [
        <WordInput
          key={headingPath(name)}
          label={`${label}: heading`}
          description={description}
          {...input(headingPath(name))}
        />,
        <WordInput key={textPath(name)} label={`${label}: text`} {...input(textPath(name))} />,
      ])}
      <GroupTitle>Chat sentences</GroupTitle>
      <SectionNote>The sentences the chat draws when one of its requests is refused.</SectionNote>
      {TRANSPORT_MEMBERS.map(({ name, label, description }) => (
        <WordInput
          key={transportPath(name)}
          label={label}
          description={description}
          {...input(transportPath(name))}
        />
      ))}
    </>
  ),
};

export function WordsPanel({ route }: RoutePanelProps): ReactNode {
  return <RouteRecordPanel record={WORDS} identity={route.our_identity} />;
}
