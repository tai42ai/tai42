/**
 * The words the form card and the question card share: the caller's where the send set
 * them, else the platform's own.
 */
import type { FieldWording, FormWording } from '@/transcript-model';

/** The badge of a card an ended session shuts out. */
export const SESSION_ENDED_BADGE = 'Session ended';

/** The button that returns to a stepped form's previous step. */
const BACK_LABEL = 'Back';

const NO_FIELDS: Readonly<Record<string, FieldWording>> = {};

export interface FormWords {
  readonly submit: string;
  readonly back: string;
  readonly fields: Readonly<Record<string, FieldWording>>;
  /** `null` when the send set none, so the form draws its own line. */
  readonly stepProgress: string | null;
}

/** A form's words; `submitLabel` names the terminal button when the send does not. */
export function resolveFormWords(
  form: FormWording | null | undefined,
  submitLabel: string,
): FormWords {
  return {
    submit: form?.submit ?? submitLabel,
    back: form?.back ?? BACK_LABEL,
    fields: form?.fields ?? NO_FIELDS,
    stepProgress: form?.stepProgress ?? null,
  };
}
