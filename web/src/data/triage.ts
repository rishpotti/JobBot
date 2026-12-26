import { useCallback } from 'react';
import type { JobAction } from './api';
import { errorMessage } from './errors';
import { useAct } from './queries';
import { useToast } from '../ui/Toast';

const DONE: Record<Exclude<JobAction, 'undo'>, string> = {
  applied: 'Marked applied',
  skip: 'Marked not interested',
  manual: 'Set to manual only',
  ready: 'Back to ready',
};

/** What screens call for a triage action: optimistic update, a toast with Undo, an error toast on refusal. */
export function useTriage() {
  const act = useAct();
  const toast = useToast();
  const { mutateAsync } = act;
  const fail = useCallback((e: unknown) => toast.show({ message: errorMessage(e), tone: 'error' }), [toast]);
  const run = useCallback(async (jobKey: string, action: JobAction, label?: string) => {
    try {
      await mutateAsync({ jobKey, action });
    } catch (e) {
      fail(e);
      return;
    }
    if (action === 'undo') { toast.show({ message: 'Undone' }); return; }
    toast.show({
      message: `${label ? label + ': ' : ''}${DONE[action]}`,
      action: {
        label: 'Undo',
        onAction: () => void mutateAsync({ jobKey, action: 'undo' }).then(() => toast.show({ message: 'Undone' }), fail),
      },
    });
  }, [mutateAsync, toast, fail]);
  return { run, pending: act.isPending };
}
