import { useTriage } from '../data/triage';

/** Triage actions for screens: `act` (with an Undo toast), `undoLast` (`z`: the last job acted on anywhere),
 *  `canUndo(jobKey)` (the drawer's Undo targets its own job and is enabled only when that job has an undoable action). */
export function useJobActions() {
  const { run, undoLast, canUndo, pending } = useTriage();
  return { act: run, undoLast, canUndo, pending };
}
