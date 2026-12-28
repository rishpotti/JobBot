import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { JobAction, JobRow } from '../data/api';
import { errorMessage } from '../data/errors';
import { useDocuments, useJobDescription } from '../data/queries';
import { Badge, Button, Drawer, ExternalLink, Spinner, StatusPill, useToast } from '../ui';
import { useBackend } from '../data/backend';
import { openBlankTab, REVOKE_AFTER_MS, showPdf, type PdfHandle } from './documents';
import { useQueue } from './queue';
import { useJobActions } from './actions';
import { dateOnly, salary } from './format';
import { applyBlock, canAct, retailorable, tailorable } from './jobsView';

const ACTIONS: { action: JobAction; label: string }[] = [
  { action: 'applied', label: 'Mark applied' },
  { action: 'skip', label: 'Not interested' },
  { action: 'manual', label: 'Manual only' },
  { action: 'ready', label: 'Back to ready' },
];

function Field({ name, children }: { name: string; children: ReactNode }) {
  if (children === '' || children === null || children === undefined) return null;
  return (
    <div>
      <dt className="text-xs uppercase tracking-wide text-mut">{name}</dt>
      <dd className="whitespace-pre-wrap break-words">{children}</dd>
    </div>
  );
}

function Description({ postingId }: { postingId: number }) {
  const q = useJobDescription(postingId);
  if (q.isError) return <p role="alert" className="text-err">{errorMessage(q.error)}</p>;
  if (q.data === undefined) return <Spinner label="Loading description" />;
  return <pre className="max-h-96 overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-line bg-card p-3 font-sans">{q.data || 'No description saved.'}</pre>;
}

/** Placeholder lines for the fields that arrive with the full row. */
function Skeleton() {
  return (
    <div role="status" aria-label="Loading details" className="flex flex-col gap-3">
      {[60, 90, 75, 40].map((w) => <div key={w} aria-hidden="true" className="h-4 animate-pulse rounded bg-card" style={{ width: `${w}%` }} />)}
    </div>
  );
}

const KIND_LABEL = { resume: 'Resume (PDF)', cover_letter: 'Cover letter (PDF)' } as const;

/** Buttons for the stored PDFs: tap fetches the content and opens it in a new tab. */
function Documents({ jobKey }: { jobKey: string }) {
  const docs = useDocuments(jobKey);
  const { data } = useBackend();
  const toast = useToast();
  const [busy, setBusy] = useState<number | null>(null);
  const [link, setLink] = useState<{ url: string; name: string } | null>(null);
  const last = useRef<PdfHandle | null>(null);
  const clear = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => { clearTimeout(clear.current); last.current?.revoke(); }, []);
  if (!docs.data?.length) return null;
  const open = async (id: number, name: string) => {
    // The tab opens now, inside the tap; the PDF is pointed into it once fetched.
    const w = openBlankTab();
    setBusy(id);
    try {
      const b64 = await data.documentContent(id);
      if (!b64) throw new Error('The document is empty.');
      last.current?.revoke();
      const h = showPdf(b64, w);
      last.current = h;
      setLink({ url: h.url, name });
      clearTimeout(clear.current);
      clear.current = setTimeout(() => setLink(null), REVOKE_AFTER_MS);
      if (!w) toast.show({ message: 'The browser blocked the new tab. Allow pop-ups for this site and tap again, or use the Download link.', tone: 'error' });
    } catch (e) {
      w?.close();
      toast.show({ message: errorMessage(e), tone: 'error' });
    } finally {
      setBusy(null);
    }
  };
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap gap-2" role="group" aria-label="Documents">
        {docs.data.map((d) => (
          <Button key={d.id} disabled={busy === d.id} onClick={() => void open(d.id, d.file_name)} title={d.file_name}>{KIND_LABEL[d.kind]}</Button>
        ))}
      </div>
      {link && <a href={link.url} download={link.name} className="self-start">Download {link.name}</a>}
    </div>
  );
}

/** Everything about one job. All posting-derived text renders as text only. */
/** `partial`: `job` is the lean row from the list; the heavy fields, documents and description are still arriving. */
export function JobDrawer({ job, loading, partial = false, onClose }: { job: JobRow | null; loading: boolean; partial?: boolean; onClose: () => void }) {
  const { act, canUndo, pending } = useJobActions();
  const { queue, pending: queuing } = useQueue();
  const [shown, setShown] = useState<number | null>(null);
  const open = loading || !!job;
  return (
    <Drawer open={open} onOpenChange={(o) => { if (!o) { setShown(null); onClose(); } }}
      title={job ? `${job.company}: ${job.title}` : 'Job'} description={job ? job.location : undefined}>
      {!job ? <Spinner /> : (
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill status={job.status} />
            {job.hot && <Badge tone="hot">Hot</Badge>}
            {job.archived && <Badge>Archived</Badge>}
            <ExternalLink href={job.url} className="ml-auto">Open posting</ExternalLink>
          </div>
          <div className="flex flex-wrap gap-2" role="group" aria-label="Actions">
            {ACTIONS.filter(({ action }) => canAct(job.status, action)).map(({ action, label }) => (
              <Button key={action} disabled={pending}
                variant={action === 'applied' ? 'primary' : 'secondary'}
                onClick={() => void act(job.job_key, action, job.company)}>{label}</Button>
            ))}
            <Button variant="ghost" disabled={pending || !canUndo(job.job_key)} onClick={() => void act(job.job_key, 'undo')}>Undo</Button>
          </div>
          {!job.archived && (tailorable(job) || retailorable(job) || job.status === 'ready') && (
            <div className="flex flex-wrap gap-2" role="group" aria-label="Run on the laptop">
              {tailorable(job) && (
                <Button disabled={queuing} onClick={() => void queue('tailor', { job_keys: [job.job_key], force: false }, `tailor ${job.company}`)}>Tailor</Button>
              )}
              {retailorable(job) && (
                <Button disabled={queuing} onClick={() => void queue('tailor', { job_keys: [job.job_key], force: true }, `re-tailor ${job.company}`)}>Re-tailor</Button>
              )}
              {job.status === 'ready' && !applyBlock(job) && (
                <>
                  <Button disabled={queuing} onClick={() => void queue('apply', { n: 1, job_keys: [job.job_key], dry: false }, `apply to ${job.company}`)}>Apply</Button>
                  <Button variant="ghost" disabled={queuing} onClick={() => void queue('apply', { n: 1, job_keys: [job.job_key], dry: true }, `dry run for ${job.company}`)}>Dry run</Button>
                </>
              )}
            </div>
          )}
          {!partial && !job.archived && ['ready', 'manual'].includes(job.status.trim().toLowerCase()) && applyBlock(job) && (
            <p className="text-mut">{applyBlock(job)}</p>
          )}
          {partial ? <Skeleton /> : <Documents jobKey={job.job_key} />}
          {partial ? null : <dl className="grid gap-3">
            <Field name="Needs you">{job.needs_human_reason}</Field>
            <Field name="Fit / pay / priority">
              {[job.fit_score !== null && `Fit ${job.fit_score}`, job.pay_score !== null && `Pay ${job.pay_score}`, job.priority !== null && `Priority ${job.priority}`].filter(Boolean).join(' · ')}
            </Field>
            <Field name="Fit notes">{job.fit_notes}</Field>
            <Field name="Must have">{job.must_haves}</Field>
            <Field name="Nice to have">{job.nice_to_haves}</Field>
            <Field name="Missing">{job.missing_reqs}</Field>
            <Field name="Salary">{salary(job.salary_min, job.salary_max, job.salary_currency)}</Field>
            <Field name="Region">{job.region}</Field>
            <Field name="Applies through">{[job.ats, job.source].filter(Boolean).join(' · ')}</Field>
            <Field name="Posted">{dateOnly(job.posted_at)}</Field>
            <Field name="First seen">{dateOnly(job.scraped_at)}</Field>
            <Field name="Resume">{[job.tailor_decision, job.coverage && `coverage ${job.coverage}`, job.resume_file].filter(Boolean).join(' · ')}</Field>
            <Field name="Cover letter">{job.cover_letter_file}</Field>
            <Field name="Apply notes">{job.apply_notes}</Field>
            <Field name="Applied">{dateOnly(job.applied_at)}</Field>
            <Field name="Confirmation">{job.confirmation}</Field>
            <Field name="Outcome">{[job.outcome, dateOnly(job.outcome_date)].filter(Boolean).join(' · ')}</Field>
            <Field name="My notes">{job.my_notes}</Field>
          </dl>}
          <section aria-label="Description">
            {partial ? <Button disabled>Show description</Button> : shown === job.posting_id
              ? <Description postingId={job.posting_id} />
              : <Button onClick={() => setShown(job.posting_id)}>Show description</Button>}
          </section>
        </div>
      )}
    </Drawer>
  );
}
