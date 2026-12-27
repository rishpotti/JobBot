import { useRuns } from '../data/queries';
import { Badge, Card, EmptyState } from '../ui';
import { age, nowMs } from './format';
import { Loaded } from './parts';

const STALE_H = 36;

/** The scraper logs comma lists of ats/boards/lists/digest (digest is not a scrape); rating logs rate..., contacts contacts.... */
export function isScrapeMode(mode: string): boolean {
  return mode.split(',').some((m) => ['ats', 'boards', 'lists'].includes(m.trim()));
}

/** Source errors in one run (the pipeline joins them with '; '). */
export function errorCount(errors: string): number {
  return errors.trim() ? errors.split('; ').filter((e) => e.trim()).length : 0;
}

/** A recorded scraper run with status error only had source errors (404s, 429s): a run that fails stops before it
 * writes and records nothing, which shows as Stale. Other runs (rating, contacts) with status error did fail. */
export function runOutcome(r: { mode: string; status: string }): 'ok' | 'source_errors' | 'failed' {
  if (r.status === 'ok') return 'ok';
  return isScrapeMode(r.mode) ? 'source_errors' : 'failed';
}

/** The scraper/run health cards and tables; shown on the Activity screen under the laptop's queue. */
export function HealthSections() {
  const q = useRuns(50);
  return (
    <>
      <Loaded q={q}>{(runs) => {
        const lastScrape = runs.find((r) => isScrapeMode(r.mode));
        const hours = lastScrape ? (nowMs() - Date.parse(lastScrape.run_at)) / 3_600_000 : Infinity;
        const failed = runs.filter((r) => runOutcome(r) === 'failed');
        const lastErrors = lastScrape ? errorCount(lastScrape.errors) : 0;
        return (
          <>
            <Card>
              <p className="text-mut">Last scraper run{lastScrape ? ` (${lastScrape.mode})` : ''}</p>
              {lastScrape ? (
                <p className="text-lg font-semibold">
                  {age(lastScrape.run_at)} ago{' '}
                  {hours > STALE_H ? <Badge tone="err">Stale</Badge> : <Badge tone="ok">Fresh</Badge>}
                  {lastErrors > 0 && <> <Badge>{lastErrors} source error{lastErrors === 1 ? '' : 's'}</Badge></>}
                </p>
              ) : <p className="text-lg font-semibold">No scraper run recorded <Badge tone="err">Stale</Badge></p>}
            </Card>
            <section aria-labelledby="e-h" className="flex flex-col gap-2">
              <h2 id="e-h" className="text-lg font-semibold">Failed runs ({failed.length})</h2>
              {failed.length === 0 ? <p className="text-mut">No failed runs recently.</p> : (
                <ul className="flex flex-col gap-1">
                  {failed.map((r) => <li key={r.id} className="text-err">{r.mode} {age(r.run_at)} ago: {r.errors || r.note || 'no detail'}</li>)}
                </ul>
              )}
              {lastScrape && lastErrors > 0 && (
                <details className="text-mut">
                  <summary className="cursor-pointer">Source errors in the last scraper run ({lastErrors})</summary>
                  <ul className="mt-1 flex flex-col gap-1 break-words">
                    {lastScrape.errors.split('; ').filter((e) => e.trim()).map((e, i) => <li key={i}>{e}</li>)}
                  </ul>
                </details>
              )}
            </section>
            <section aria-labelledby="r-h" className="flex flex-col gap-2">
              <h2 id="r-h" className="text-lg font-semibold">Recent runs</h2>
              {runs.length === 0 ? <EmptyState title="No runs yet">Runs appear after the first scheduled scrape.</EmptyState> : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left">
                    <thead className="text-mut"><tr>
                      <th scope="col" className="p-2">When</th><th scope="col" className="p-2">Run</th><th scope="col" className="p-2">Result</th>
                      <th scope="col" className="p-2 text-right">Rows</th><th scope="col" className="p-2 text-right">Seconds</th>
                    </tr></thead>
                    <tbody>
                      {runs.map((r) => (
                        <tr key={r.id} className="border-t border-line">
                          <td className="p-2" title={r.run_at}>{age(r.run_at)} ago</td>
                          <td className="p-2">{r.mode}{r.slot ? ` (${r.slot})` : ''}</td>
                          <td className="p-2"><OutcomeBadge run={r} /> {r.note}</td>
                          <td className="p-2 text-right tabular-nums">{r.rows_written}</td>
                          <td className="p-2 text-right tabular-nums">{Math.round(r.duration_s)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </>
        );
      }}</Loaded>
    </>
  );
}

function OutcomeBadge({ run }: { run: { mode: string; status: string; errors: string } }) {
  const o = runOutcome(run);
  if (o === 'ok') return <Badge tone="ok">OK</Badge>;
  if (o === 'failed') return <Badge tone="err">Failed</Badge>;
  const n = errorCount(run.errors);
  return <Badge>{n ? `OK, ${n} source error${n === 1 ? '' : 's'}` : 'OK'}</Badge>;
}
