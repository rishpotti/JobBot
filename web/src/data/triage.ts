import { useCallback, useSyncExternalStore } from 'react';
import type { JobAction } from './api';
import { ApiError, errorMessage } from './errors';
import { useAct } from './queries';
import { useToast } from '../ui/Toast';

const DONE: Record<Exclude<JobAction, 'undo'>, string> = {
  applied: 'Marked applied',
  skip: 'Marked not interested',
  manual: 'Set to manual only',
  ready: 'Back to ready',
};

// Which jobs have an action the user can still undo, and which one was acted on last (`z`). Shared by every screen.
const store = { last: null as string | null, undoable: new Set<string>(), version: 0 };
const listeners = new Set<() => void>();
const bump = () => { store.version += 1; for (const l of [...listeners]) l(); };
const mark = (k: string) => { store.undoable.add(k); store.last = k; bump(); };
const unmark = (k: string) => { store.undoable.delete(k); if (store.last === k) store.last = null; bump(); };
export function resetUndoState() { store.undoable.clear(); store.last = null; bump(); }

/** What screens call for a triage action: optimistic update, a toast with Undo, an error toast on refusal. */
export function useTriage() {
  const act = useAct();
  const toast = useToast();
  useSyncExternalStore((l) => { listeners.add(l); return () => void listeners.delete(l); }, () => store.version);
  const { mutateAsync } = act;
  const fail = useCallback((e: unknown) => toast.show({ message: errorMessage(e), tone: 'error' }), [toast]);

  const undo = useCallback(async (jobKey: string) => {
    try {
      await mutateAsync({ jobKey, action: 'undo' });
      unmark(jobKey);
      toast.show({ message: 'Undone' });
    } catch (e) {
      if (e instanceof ApiError && e.code === '55000') unmark(jobKey); // nothing (left) to undo
      fail(e);
    }
  }, [mutateAsync, toast, fail]);

  const run = useCallback(async (jobKey: string, action: JobAction, label?: string) => {
    if (action === 'undo') return undo(jobKey);
    try {
      await mutateAsync({ jobKey, action });
    } catch (e) {
      fail(e);
      return;
    }
    mark(jobKey);
    toast.show({
      message: `${label ? label + ': ' : ''}${DONE[action]}`,
      action: { label: 'Undo', onAction: () => void undo(jobKey) },
    });
  }, [mutateAsync, toast, fail, undo]);

  const undoLast = useCallback(() => (store.last ? undo(store.last) : Promise.resolve()), [undo]);
  const canUndo = (jobKey: string) => store.undoable.has(jobKey);
  return { run, undoLast, canUndo, pending: act.isPending };
}
