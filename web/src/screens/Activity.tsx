import type { CommandRow } from '../data/api';
import { errorMessage } from '../data/errors';
import { useAgent, useCancelCommand, useCommands } from '../data/queries';
import { Badge, Button, Card, EmptyState, useToast } from '../ui';
import { age } from './format';
import { HealthSections } from './Health';
import { PauseControls } from './PauseControls';
import { Loaded, Page } from './parts';
import { plural } from './queue';

const KIND_LABEL: Record<string, string> = { apply: 'Apply', tailor: 'Tailor', rate: 'Rate jobs', pause: 'Pause', resume: 'Resume' };
const STATUS_TONE = { queued: 'neutral', running: 'hot', done: 'ok', failed: 'err', cancelled: 'neutral', expired: 'neutral' } as const;

/** One line saying what a command is for: its job keys, a count, or its settings. */
export function describeCommand(c: Pick<CommandRow, 'kind' | 'payload'>): string {
  const p = c.payload;
  const keys = Array.isArray(p.job_keys) ? (p.job_keys as string[]) : [];
  const shown = keys.length > 2 ? `${keys.slice(0, 2).join(', ')} +${keys.length - 2}` : keys.join(', ');
  switch (c.kind) {
    case 'apply': return `${keys.length ? shown : `top ${Number(p.n ?? 0)}`}${p.dry ? ' (dry run)' : ''}`;
    case 'tailor': return `${shown || plural(keys.length, 'job')}${p.force ? ' (re-tailor)' : ''}`;
    case 'pause': return p.hours ? `${p.hours} h` : 'until resumed';
    case 'rate': return p.fresh ? 'fresh' : '';
    default: return '';
  }
}

/** What the agent reported back: a summary, and the jobs it skipped (with why) in a tailor or apply command. */
export function ResultNote({ c }: { c: Pick<CommandRow, 'result'> }) {
  const r = c.result;
  if (!r) return null;
  const skipped = Array.isArray(r.skipped) ? (r.skipped as { job_key?: unknown; reason?: unknown }[]) : [];
  const summary = typeof r.summary === 'string' ? r.summary : '';
  if (!summary && skipped.length === 0) return null;
  return (
    <div className="break-words text-mut">
      {summary && <p>{summary}</p>}
      {skipped.length > 0 && (
        <p>Skipped {plural(skipped.length, 'job')}: {skipped.map((s) => `${String(s.job_key ?? '')}${s.reason ? ` (${String(s.reason)})` : ''}`).join(', ')}</p>
      )}
    </div>
  );
}

function LaptopCard() {
  const q = useAgent();
  return (
    <Card className="flex flex-col gap-2">
      <h2 className="text-lg font-semibold">Laptop</h2>
      <Loaded q={q}>{(a) => (
        <>
          <p className="flex flex-wrap items-center gap-2">
            <span aria-hidden="true" className={`inline-block size-3 rounded-full ${a.online ? 'bg-ok' : 'bg-err'}`} />
            <span className="font-semibold">{a.online ? 'Online' : 'Offline'}</span>
            {a.host && <span className="text-mut">{a.host}</span>}
            <span className="text-mut">{a.last_seen_at ? `last seen ${age(a.last_seen_at)} ago` : 'never seen: start the agent on the laptop'}</span>
          </p>
          <PauseControls />
        </>
      )}</Loaded>
    </Card>
  );
}

function RunningNow() {
  const agent = useAgent().data;
  const running = agent?.running ?? [];
  return (
    <section aria-labelledby="run-h" className="flex flex-col gap-2">
      <h2 id="run-h" className="text-lg font-semibold">Running now</h2>
      {running.length === 0 ? <p className="text-mut">Nothing is running.</p> : (
        <ul className="flex flex-col gap-2">
          {running.map((r) => (
            <li key={r.command_id}>
              <Card className="flex flex-wrap items-center gap-2">
                <Badge tone="hot">Running</Badge>
                <span className="font-semibold">{KIND_LABEL[r.kind] ?? r.kind}</span>
                <span className="text-mut">#{r.command_id} · started {age(r.started_at)} ago{r.job_keys.length ? ` · ${plural(r.job_keys.length, 'job')}` : ''}</span>
                {(r.kind === 'apply' || r.kind === 'tailor') && (
                  <p className="w-full text-sm text-mut">Answer it in the Claude app: session “JobBot {r.kind} #{r.command_id}”.</p>
                )}
              </Card>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function Queue() {
  const q = useCommands();
  const cancel = useCancelCommand();
  const toast = useToast();
  const doCancel = async (c: CommandRow) => {
    try {
      await cancel.mutateAsync(c.id);
      toast.show({ message: c.status === 'queued' ? `Cancelled ${KIND_LABEL[c.kind] ?? c.kind} #${c.id}` : `Cancelling ${KIND_LABEL[c.kind] ?? c.kind} #${c.id}: the laptop stops it shortly` });
    } catch (e) {
      toast.show({ message: errorMessage(e), tone: 'error' });
    }
  };
  return (
    <section aria-labelledby="queue-h" className="flex flex-col gap-2">
      <h2 id="queue-h" className="text-lg font-semibold">Queue</h2>
      <Loaded q={q}>{(rows) => rows.length === 0
        ? <EmptyState title="Nothing queued">Queue a tailor or apply from Jobs, or from Today.</EmptyState>
        : (
          <ul aria-label="Commands" className="flex flex-col gap-2">
            {rows.map((c) => (
              <li key={c.id}>
                <Card className="flex flex-col gap-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold">{KIND_LABEL[c.kind] ?? c.kind}</span>
                    <Badge tone={STATUS_TONE[c.status]}>{c.cancel_requested && c.status === 'running' ? 'Cancelling' : c.status}</Badge>
                    <span className="min-w-0 flex-1 break-words text-mut">{describeCommand(c)}</span>
                    <span className="text-mut" title={c.created_at}>{age(c.created_at)} ago</span>
                    {(c.status === 'queued' || c.status === 'running') && (
                      <Button disabled={cancel.isPending || c.cancel_requested} onClick={() => void doCancel(c)}
                        aria-label={`Cancel ${KIND_LABEL[c.kind] ?? c.kind} #${c.id}`}>Cancel</Button>
                    )}
                  </div>
                  {c.error && <p className="break-words text-err">{c.error}</p>}
                  <ResultNote c={c} />
                </Card>
              </li>
            ))}
          </ul>
        )}
      </Loaded>
    </section>
  );
}

export function Activity() {
  return (
    <Page title="Activity">
      <LaptopCard />
      <RunningNow />
      <Queue />
      <HealthSections />
    </Page>
  );
}
