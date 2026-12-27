import { useState } from 'react';
import { Button, Checkbox } from '../ui';
import { plural, useQueue } from './queue';

export const APPLY_MAX = 10;
export const TAILOR_MAX = 25;

/** Action bar for Select mode: queue tailoring, re-tailoring or an apply session for the ticked jobs. */
export function SelectBar({ keys, onClear }: { keys: string[]; onClear: () => void }) {
  const { queue, pending } = useQueue();
  const [dry, setDry] = useState(false);
  const n = keys.length;
  const run = async (kind: 'tailor' | 'apply', what: string, payload: Record<string, unknown>) => {
    if (await queue(kind, payload, what)) onClear();
  };
  const tooManyApply = n > APPLY_MAX;
  const tooManyTailor = n > TAILOR_MAX;
  return (
    <div role="region" aria-label="Selected jobs" className="sticky bottom-0 z-10 flex flex-wrap items-center gap-2 rounded-lg border border-acc bg-bg p-2 shadow-lg">
      <span className="tabular-nums" aria-live="polite">{n} selected</span>
      <Button disabled={pending || n === 0 || tooManyTailor} onClick={() => void run('tailor', `tailor ${plural(n, 'job')}`, { job_keys: keys, force: false })}>Tailor ({n})</Button>
      <Button disabled={pending || n === 0 || tooManyTailor} onClick={() => void run('tailor', `re-tailor ${plural(n, 'job')}`, { job_keys: keys, force: true })}>Re-tailor ({n})</Button>
      <Button variant="primary" disabled={pending || n === 0 || tooManyApply}
        onClick={() => void run('apply', `${dry ? 'dry run of ' : ''}apply to ${plural(n, 'job')}`, { n, job_keys: keys, dry })}>Apply ({n})</Button>
      <Checkbox label="Dry run" checked={dry} onChange={(e) => setDry(e.target.checked)} />
      <Button variant="ghost" disabled={n === 0} onClick={onClear}>Clear</Button>
      {(tooManyApply || tooManyTailor) && (
        <p className="basis-full text-mut">Apply takes up to {APPLY_MAX} jobs at a time and Tailor up to {TAILOR_MAX}.</p>
      )}
    </div>
  );
}
