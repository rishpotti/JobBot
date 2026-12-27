import { useState } from 'react';
import { Button, Checkbox } from '../ui';
import type { JobRow } from '../data/api';
import { pickable, retailorable, tailorable } from './jobsView';
import { plural, useQueue } from './queue';

export const APPLY_MAX = 10;
export const TAILOR_MAX = 25;

/** Action bar for Select mode: queue tailoring, re-tailoring or an apply session for the ticked jobs. */
export function SelectBar({ keys, rows, onClear }: { keys: string[]; rows: JobRow[]; onClear: () => void }) {
  const { queue, pending } = useQueue();
  const [dry, setDry] = useState(false);
  const n = keys.length;
  const run = async (kind: 'tailor' | 'apply', what: string, payload: Record<string, unknown>) => {
    if (await queue(kind, payload, what)) onClear();
  };
  // Only rows the laptop will accept (the dashboard's rules): Tailor for rated rows with no resume, Re-tailor for ready/manual rows with one.
  const tailorKeys = rows.filter(tailorable).map((r) => r.job_key);
  const retailorKeys = rows.filter(retailorable).map((r) => r.job_key);
  const applyKeys = rows.filter(pickable).map((r) => r.job_key);
  const na = applyKeys.length;
  const tooManyApply = na > APPLY_MAX;
  const tooManyTailor = tailorKeys.length > TAILOR_MAX;
  const tooManyRetailor = retailorKeys.length > TAILOR_MAX;
  return (
    <div role="region" aria-label="Selected jobs" className="sticky bottom-0 z-10 flex flex-wrap items-center gap-2 rounded-lg border border-acc bg-bg p-2 shadow-lg">
      <span className="tabular-nums" aria-live="polite">{n} selected</span>
      <Button disabled={pending || tailorKeys.length === 0 || tooManyTailor}
        onClick={() => void run('tailor', `tailor ${plural(tailorKeys.length, 'job')}`, { job_keys: tailorKeys, force: false })}>Tailor ({tailorKeys.length})</Button>
      <Button disabled={pending || retailorKeys.length === 0 || tooManyRetailor}
        onClick={() => void run('tailor', `re-tailor ${plural(retailorKeys.length, 'job')}`, { job_keys: retailorKeys, force: true })}>Re-tailor ({retailorKeys.length})</Button>
      <Button variant="primary" disabled={pending || na === 0 || tooManyApply}
        onClick={() => void run('apply', `${dry ? 'dry run of ' : ''}apply to ${plural(na, 'job')}`, { n: na, job_keys: applyKeys, dry })}>Apply ({na})</Button>
      <Checkbox label="Dry run" checked={dry} onChange={(e) => setDry(e.target.checked)} />
      <Button variant="ghost" disabled={n === 0} onClick={onClear}>Clear</Button>
      {(tooManyApply || tooManyTailor || tooManyRetailor) && (
        <p className="basis-full text-mut">Apply takes up to {APPLY_MAX} jobs at a time and Tailor up to {TAILOR_MAX}.</p>
      )}
    </div>
  );
}
