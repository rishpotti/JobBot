import { useCallback } from 'react';
import type { JobAction } from '../data/api';
import { useTriage } from '../data/triage';

// The last job acted on, so `z` can undo it from any screen.
let lastKey: string | null = null;

export function useJobActions() {
  const { run, pending } = useTriage();
  const act = useCallback((jobKey: string, action: JobAction, label?: string) => {
    lastKey = action === 'undo' ? null : jobKey;
    return run(jobKey, action, label);
  }, [run]);
  const undoLast = useCallback(() => {
    if (!lastKey) return Promise.resolve();
    const k = lastKey;
    lastKey = null;
    return run(k, 'undo');
  }, [run]);
  return { act, undoLast, pending };
}
