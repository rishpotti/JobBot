import { useCallback } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { CommandKind, CommandRow } from '../data/api';
import { useBackend } from '../data/backend';
import { errorMessage } from '../data/errors';
import { keys, useQueueCommand } from '../data/queries';
import { isOnline } from '../data/remote';
import { useToast } from '../ui';

export const OFFLINE_NOTE = 'The laptop is offline; it runs when it wakes.';

/** Queue a command for the laptop agent and say so: "Queued: <what>." plus, when the agent has not been seen
 *  for 90 s, that it runs when the laptop wakes. Returns the row, or null when the server refused (error toast). */
export function useQueue() {
  const { data } = useBackend();
  const qc = useQueryClient();
  const toast = useToast();
  const { mutateAsync, isPending } = useQueueCommand();
  const queue = useCallback(async (kind: CommandKind, payload: Record<string, unknown>, what: string): Promise<CommandRow | null> => {
    let row: CommandRow;
    try {
      row = await mutateAsync({ kind, payload });
    } catch (e) {
      toast.show({ message: errorMessage(e), tone: 'error' });
      return null;
    }
    let online = true;
    try {
      // The heartbeat keeps this cached row fresh; a stale or missing one is read once (one small row).
      const agent = await qc.fetchQuery({ queryKey: keys.agent, queryFn: () => data.agentStatus(), staleTime: 30_000 });
      online = isOnline(agent.last_seen_at);
    } catch { /* unknown: do not claim the laptop is offline */ }
    toast.show({ message: `Queued: ${what}.${online ? '' : ` ${OFFLINE_NOTE}`}`, durationMs: online ? undefined : 8000 });
    return row;
  }, [mutateAsync, toast, qc, data]);
  return { queue, pending: isPending };
}

export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
