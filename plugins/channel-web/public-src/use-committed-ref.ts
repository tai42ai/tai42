/** A ref to the value of the last committed render, for a callback that runs after it. */
import type { RefObject } from 'react';
import { useLayoutEffect, useRef } from 'react';

export function useCommittedRef<T>(value: T): RefObject<T> {
  const ref = useRef(value);
  useLayoutEffect(() => {
    ref.current = value;
  }, [value]);
  return ref;
}
