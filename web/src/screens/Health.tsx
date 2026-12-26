import { useRuns } from '../data/queries';
import { Badge, Card, EmptyState } from '../ui';
import { age, nowMs } from './format';
import { Loaded, Page } from './parts';

const STALE_H = 36;

/** The scraper logs comma lists of ats/boards/lists/digest (digest is not a scrape); rating logs rate..., contacts contacts.... */
export function isScrapeMode(mode: string): boolean {
  return mode.split(',').some((m) => ['ats', 'boards', 'lists'].includes(m.trim()));
}

export function Health() {
  const q = useRuns(50);
  return (
    <Page title="Health">
      <Loaded q={q}>{(runs) => {
        const lastScrape = runs.find((r) => isScrapeMode(r.mode));
        const hours = lastScrape ? (nowMs() - Date.parse(lastScrape.run_at)) / 3_600_000 : Infinity;
        const errors = runs.filter((r) => r.status === 'error');
        return (
          <>
            <Card>
              <p className="text-mut">Last scraper run{lastScrape ? ` (${lastScrape.mode})` : ''}</p>
              {lastScrape ? (
                <p className="text-lg font-semibold">
                  {age(lastScrape.run_at)} ago{' '}
                  {hours > STALE_H ? <Badge tone="err">Stale</Badge> : <Badge tone="ok">Fresh</Badge>}
                  {lastScrape.status === 'error' && <> <Badge tone="err">Failed</Badge></>}
                </p>
              ) : <p className="text-lg font-semibold">No scraper run recorded <Badge tone="err">Stale</Badge></p>}
            </Card>
            <section aria-labelledby="e-h" className="flex flex-col gap-2">
              <h2 id="e-h" className="text-lg font-semibold">Errors ({errors.length})</h2>
              {errors.length === 0 ? <p className="text-mut">No errors in the recent runs.</p> : (
                <ul className="flex flex-col gap-1">
                  {errors.map((r) => <li key={r.id} className="text-err">{r.mode} {age(r.run_at)} ago: {r.errors || 'no detail'}</li>)}
                </ul>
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
                          <td className="p-2"><Badge tone={r.status === 'ok' ? 'ok' : 'err'}>{r.status === 'ok' ? 'OK' : 'Error'}</Badge> {r.note}</td>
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
    </Page>
  );
}
