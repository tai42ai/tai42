/**
 * A section of a web route's drill-in that edits one record the route sets whole: one input
 * per member, filled with what is stored; an empty input is a member left unset. Save
 * replaces the whole record with the set inputs, and is off while no input is set (the door
 * refuses an empty record) or while an input holds a text that is no value yet; Clear deletes
 * it after a confirm. Each is left out where the caller may not write its door. Each of the
 * record's three doors surfaces its failures LOUDLY here: a save the door refuses for its
 * members shows on those members' inputs, every other failure as an error.
 *
 * It renders only SDK components and tokens, so it themes with the host in both themes.
 */
import {
  Button,
  ConfirmDialog,
  errorMessage,
  ErrorState,
  FormReadyScope,
  Skeleton,
  Stack,
  useApi,
  useCanWrite,
  useFormReadiness,
} from '@tai42/studio-sdk';
import { type QueryKey, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { type CSSProperties, Fragment, type ReactNode, useState } from 'react';

import { memberRefusals } from './door-refusals';
import type { ApiRequest } from './gate-client';
import { RouteSection, SectionCard } from './RouteSection';

const actionsStyle: CSSProperties = {
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: 'var(--tai-space-3)',
};

const groupTitleStyle: CSSProperties = { margin: 0, fontSize: 'var(--tai-text-md)' };
const noteStyle: CSSProperties = { margin: 0, color: 'var(--tai-color-text-muted)' };

/** One input's value per member, keyed by the member's dotted path in the record: the same
 *  path a refused save names. An empty string is a member left unset; `null` is a list stored
 *  with no item, until its input is edited. */
export type Drafts = Readonly<Record<string, string | null>>;

/** What a member's input is drawn with. */
export interface MemberInput {
  readonly value: string;
  /** The member is a list stored with no item, not one left unset. */
  readonly storedEmpty: boolean;
  readonly error: string | undefined;
  readonly edit: (value: string) => void;
}

/** One record of a web route: its doors, how inputs edit it, and its words. `T` is the
 *  record as its doors answer it. */
export interface RouteRecord<T> {
  /** The path the record's doors live under; a route's identity is its one segment more. */
  readonly prefix: (base: string) => string;
  readonly queryKey: (identity: string) => QueryKey;
  /** The stored record; `null` when none is set. */
  readonly read: (
    request: ApiRequest,
    base: string,
    identity: string,
    signal: AbortSignal,
  ) => Promise<T | null>;
  readonly replace: (request: ApiRequest, base: string, identity: string, record: T) => Promise<T>;
  readonly clear: (request: ApiRequest, base: string, identity: string) => Promise<unknown>;
  /** Every member path an input edits. */
  readonly memberPaths: ReadonlySet<string>;
  /** The inputs' values for a stored record (`null`: none stored). */
  readonly draftsOf: (record: T | null) => Drafts;
  /** The record the set inputs make; `null` while none is set. */
  readonly recordOf: (drafts: Drafts) => T | null;
  /** The section's title; in lower case, what its buttons and dialog call the record. */
  readonly title: string;
  readonly unavailable: string;
  /** Shown while none is stored. */
  readonly noneStored: string;
  /** What a clear does, in its dialog. */
  readonly clearing: string;
  /** Every input, in its groups. */
  readonly inputs: (member: (path: string) => MemberInput) => ReactNode;
}

export function SectionNote({ children }: { readonly children: ReactNode }): ReactNode {
  return <p style={noteStyle}>{children}</p>;
}

export function GroupTitle({ children }: { readonly children: ReactNode }): ReactNode {
  return <h3 style={groupTitleStyle}>{children}</h3>;
}

interface SectionProps<T> {
  readonly record: RouteRecord<T>;
  readonly base: string;
  readonly identity: string;
}

export function RouteRecordPanel<T>({
  record,
  identity,
}: {
  readonly record: RouteRecord<T>;
  readonly identity: string;
}): ReactNode {
  return (
    <RouteSection title={record.title} unavailable={record.unavailable}>
      {(base) => <RecordSection record={record} base={base} identity={identity} />}
    </RouteSection>
  );
}

function RecordSection<T>({ record, base, identity }: SectionProps<T>): ReactNode {
  const api = useApi();
  const stored = useQuery({
    queryKey: record.queryKey(identity),
    queryFn: ({ signal }) => record.read(api.request, base, identity, signal),
  });

  let body: ReactNode;
  if (stored.isPending) {
    body = <Skeleton height={240} />;
  } else if (stored.isError) {
    body = (
      <ErrorState message={errorMessage(stored.error)} onRetry={() => void stored.refetch()} />
    );
  } else {
    body = <RecordForm record={record} base={base} identity={identity} stored={stored.data} />;
  }
  return <SectionCard title={record.title}>{body}</SectionCard>;
}

function RecordForm<T>({
  record,
  base,
  identity,
  stored,
}: SectionProps<T> & {
  /** What the door holds now; `null` when none is set. */
  readonly stored: T | null;
}): ReactNode {
  const api = useApi();
  const queryClient = useQueryClient();
  // The projection lists a door under its route template, not under a route's own identity.
  const canSave = useCanWrite(`${record.prefix(base)}/{identity}`, 'PUT');
  const canClear = useCanWrite(`${record.prefix(base)}/{identity}`, 'DELETE');
  const [drafts, setDrafts] = useState<Drafts>(() => record.draftsOf(stored));
  const [memberErrors, setMemberErrors] = useState<Readonly<Record<string, string>>>({});
  // The inputs' values as the last save stored them: "saved" is said while the inputs hold them.
  const [saved, setSaved] = useState<Drafts | null>(null);
  // The inputs' `key`: a box whose value was empty already is told of no change by a clear, and
  // keeps a text that is no number unless drawn anew.
  const [clears, setClears] = useState(0);
  const [confirmClear, setConfirmClear] = useState(false);
  const readiness = useFormReadiness();

  const save = useMutation({
    mutationFn: (write: { readonly next: T; readonly sent: Drafts }) =>
      record.replace(api.request, base, identity, write.next),
    onSuccess: (answer, { sent }) => {
      const answered = record.draftsOf(answer);
      queryClient.setQueryData(record.queryKey(identity), answer);
      // A change made while the save ran is not saved yet, and stays.
      setDrafts((current) => (current === sent ? answered : current));
      setSaved(answered);
    },
    onError: (error) => {
      const refused = memberRefusals(error, record.memberPaths);
      if (refused !== null) setMemberErrors(refused);
    },
  });

  const clear = useMutation({
    mutationFn: () => record.clear(api.request, base, identity),
    onSuccess: () => {
      queryClient.setQueryData(record.queryKey(identity), null);
      setDrafts(record.draftsOf(null));
      setClears((made) => made + 1);
      setMemberErrors({});
      setSaved(null);
      setConfirmClear(false);
    },
  });

  const edit = (path: string, value: string): void => {
    setDrafts((current) => ({ ...current, [path]: value }));
    setMemberErrors((current) => {
      if (!(path in current)) return current;
      const { [path]: _dropped, ...rest } = current;
      return rest;
    });
  };

  const next = record.recordOf(drafts);
  const noun = record.title.toLowerCase();

  return (
    <Stack>
      {stored === null ? <SectionNote>{record.noneStored}</SectionNote> : null}
      <FormReadyScope value={readiness.hold}>
        <Fragment key={clears}>
          {record.inputs((path) => ({
            value: drafts[path] ?? '',
            storedEmpty: drafts[path] === null,
            error: memberErrors[path],
            edit: (value) => {
              edit(path, value);
            },
          }))}
        </Fragment>
      </FormReadyScope>
      {save.isError && memberRefusals(save.error, record.memberPaths) === null ? (
        <ErrorState message={errorMessage(save.error)} />
      ) : null}
      <div style={actionsStyle}>
        {canSave ? (
          <Button
            variant="primary"
            pending={save.isPending}
            pendingLabel="Saving"
            disabled={next === null}
            aria-disabled={!readiness.ready}
            onClick={() => {
              if (next === null) return;
              setMemberErrors({});
              setSaved(null);
              save.mutate({ next, sent: drafts });
            }}
          >
            {`Save ${noun}`}
          </Button>
        ) : null}
        {stored === null || !canClear ? null : (
          <Button
            variant="danger"
            disabled={save.isPending}
            onClick={() => {
              clear.reset();
              setConfirmClear(true);
            }}
          >
            {`Clear ${noun}`}
          </Button>
        )}
        <span role="status">
          {saved === drafts && readiness.ready ? `${record.title} saved.` : null}
        </span>
      </div>
      {confirmClear ? (
        <ConfirmDialog
          title={`Clear the ${noun}`}
          confirmLabel={`Clear ${noun}`}
          pendingLabel="Clearing"
          confirmVariant="danger"
          isPending={clear.isPending}
          failure={{ error: clear.isError ? clear.error : null, scope: `clear ${noun}` }}
          onConfirm={() => {
            clear.mutate();
          }}
          onClose={() => {
            clear.reset();
            setConfirmClear(false);
          }}
        >
          <p style={{ margin: 0 }}>{record.clearing}</p>
        </ConfirmDialog>
      ) : null}
    </Stack>
  );
}
