import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { INPUT } from '../auth/AuthLayout';
import type { ApprovalRow } from '../data/api';
import { errorMessage } from '../data/errors';
import { useAnswerApproval, useApproval, useApprovalScreenshot, useNow } from '../data/queries';
import { Badge, Button, Card, Dialog, EmptyState, Spinner, useToast } from '../ui';
import { age } from './format';
import { Loaded, Page } from './parts';

export const GO_NOTE = "This is the applier's own summary of the form; the screenshot is the form itself.";

/** "1h 52m", "9m", or "" once it has passed. */
export function untilLabel(iso: string, now: number): string {
  const ms = Date.parse(iso) - now;
  if (Number.isNaN(ms) || ms <= 0) return '';
  const m = Math.ceil(ms / 60_000);
  return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`;
}

const KIND_LABEL: Record<ApprovalRow['kind'], string> = { submit: 'Submit', question: 'Question', confirm: 'Confirm' };
const VERDICT_LABEL: Record<string, string> = { go: 'Go (submit)', fix: 'Fix', skip: 'Skipped', answer: 'Answered', yes: 'Yes', no: 'No' };

export function ApprovalBadge({ a, now }: { a: ApprovalRow; now: number }) {
  if (a.status === 'answered') return <Badge tone="ok">Answered: {VERDICT_LABEL[a.verdict ?? ''] ?? a.verdict}</Badge>;
  if (a.status === 'pending' && !untilLabel(a.expires_at, now)) return <Badge tone="err">Expired</Badge>;
  if (a.status === 'pending') return <Badge tone="hot">Waiting for you</Badge>;
  return <Badge tone="neutral">{a.status === 'expired' ? 'Expired' : 'Cancelled'}</Badge>;
}

/** A pending approval in the Inbox: opens the detail page. */
export function ApprovalListItem({ a }: { a: ApprovalRow }) {
  const now = useNow(30_000);
  return (
    <li>
      <Link to={`/approvals/${a.id}`} className="block no-underline">
        <Card className="flex flex-col gap-1 hover:border-link">
          <p className="flex flex-wrap items-center gap-2">
            <Badge tone="acc">{KIND_LABEL[a.kind]}</Badge>
            <span className="font-semibold">{a.title}</span>
          </p>
          <p className="text-mut">Asked {age(a.created_at)} ago{untilLabel(a.expires_at, now) ? ` · expires in ${untilLabel(a.expires_at, now)}` : ''}</p>
        </Card>
      </Link>
    </li>
  );
}

function Screenshot({ a }: { a: ApprovalRow }) {
  // A closed approval's screenshot (up to 2 MB) is fetched only when asked for; a pending one is the point of the page.
  const [wanted, setWanted] = useState(false);
  const q = useApprovalScreenshot(a.id, a.has_screenshot && (a.status === 'pending' || wanted));
  const [big, setBig] = useState(false);
  if (!a.has_screenshot) return null;
  return (
    <section aria-label="Filled form on the laptop" className="flex flex-col gap-2">
      <h2 className="text-lg font-semibold">Filled form on the laptop</h2>
      {a.status !== 'pending' && !wanted ? <div><Button onClick={() => setWanted(true)}>Show screenshot</Button></div>
        : q.isError ? <p role="alert" className="text-err">{errorMessage(q.error)}</p>
        : q.data === undefined ? <Spinner label="Loading screenshot" />
          : q.data === null ? <p className="text-mut">No screenshot was saved.</p> : (
            <>
              <button type="button" onClick={() => setBig(true)} aria-label="Open the screenshot full size"
                className="cursor-pointer self-start rounded-md border border-line bg-card p-1">
                <img src={q.data} alt="Screenshot of the filled application form" className="max-h-96 max-w-full" />
              </button>
              <Dialog open={big} onOpenChange={setBig} title="Filled form">
                <img src={q.data} alt="Screenshot of the filled application form, full size" className="max-w-none" />
              </Dialog>
            </>
          )}
    </section>
  );
}

function Answered({ a }: { a: ApprovalRow }) {
  return (
    <Card className="flex flex-col gap-1">
      {a.answer && <p className="whitespace-pre-wrap break-words">Your answer: {a.answer}</p>}
      {a.answered_at && <p className="text-mut">Answered {age(a.answered_at)} ago. Nothing more to do here.</p>}
      {a.status === 'expired' && <p className="text-mut">This one expired; the session moved on without it.</p>}
      {a.status === 'cancelled' && <p className="text-mut">The session ended before you answered.</p>}
    </Card>
  );
}

function Controls({ a }: { a: ApprovalRow }) {
  const answer = useAnswerApproval();
  const toast = useToast();
  const [confirm, setConfirm] = useState(false);
  const [label, setLabel] = useState('');
  const [value, setValue] = useState('');
  const [reason, setReason] = useState('');
  const [text, setText] = useState('');
  const send = async (verdict: string, text = '', done?: string) => {
    try {
      await answer.mutateAsync({ id: a.id, verdict, answer: text });
      toast.show({ message: done ?? 'Sent' });
      setConfirm(false);
    } catch (e) {
      setConfirm(false);
      toast.show({ message: errorMessage(e), tone: 'error' });
    }
  };
  const busy = answer.isPending;

  if (a.kind === 'confirm') {
    return (
      <div className="flex flex-wrap gap-2" role="group" aria-label="Answer">
        <Button variant="primary" disabled={busy} onClick={() => void send('yes', '', 'Answered yes')}>Yes</Button>
        <Button disabled={busy} onClick={() => void send('no', '', 'Answered no')}>No</Button>
      </div>
    );
  }
  if (a.kind === 'question') {
    return (
      <div className="flex flex-col gap-2">
        {a.options.length > 0 && (
          <div role="group" aria-label="Options" className="flex flex-wrap gap-2">
            {a.options.map((o) => <Button key={o} aria-pressed={text === o} onClick={() => setText(o)}>{o}</Button>)}
          </div>
        )}
        <form className="flex flex-col gap-2 sm:flex-row" onSubmit={(e) => { e.preventDefault(); if (text.trim()) void send('answer', text, 'Answer sent'); }}>
          <input aria-label="Your answer" value={text} onChange={(e) => setText(e.target.value)} className={`${INPUT} flex-1`} placeholder="Your answer" />
          <Button type="submit" variant="primary" disabled={busy || !text.trim()}>Send</Button>
        </form>
        <div><Button disabled={busy} onClick={() => void send('skip', '', 'Skipped')}>Skip</Button></div>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <Button variant="primary" disabled={busy} onClick={() => setConfirm(true)} className="self-start">Go</Button>
        <p className="text-mut">{GO_NOTE}</p>
      </div>
      <form aria-label="Fix a field" className="flex flex-col gap-2" onSubmit={(e) => {
        e.preventDefault();
        if (label.trim() && value.trim()) void send('fix', `${label.trim()}: ${value.trim()}`, 'Fix sent');
      }}>
        <h3 className="font-semibold">Fix something</h3>
        <label className="flex flex-col gap-1">Field label
          <input value={label} onChange={(e) => setLabel(e.target.value)} className={INPUT} placeholder="e.g. Phone" />
        </label>
        <label className="flex flex-col gap-1">Correct value
          <input value={value} onChange={(e) => setValue(e.target.value)} className={INPUT} />
        </label>
        <div><Button type="submit" disabled={busy || !label.trim() || !value.trim()}>Send fix</Button></div>
      </form>
      <form aria-label="Skip this job" className="flex flex-col gap-2" onSubmit={(e) => { e.preventDefault(); void send('skip', reason, 'Skipped'); }}>
        <h3 className="font-semibold">Skip this job</h3>
        <label className="flex flex-col gap-1">Reason (optional)
          <input value={reason} onChange={(e) => setReason(e.target.value)} className={INPUT} />
        </label>
        <div><Button type="submit" disabled={busy}>Skip</Button></div>
      </form>
      <Dialog open={confirm} onOpenChange={setConfirm} title={`Submit the application to ${a.title}?`}
        description="This sends the application. The laptop clicks Submit once.">
        <div className="flex flex-wrap gap-2">
          <Button variant="primary" disabled={busy} onClick={() => void send('go', '', 'Go sent: the laptop submits now')}>Yes, submit</Button>
          <Button onClick={() => setConfirm(false)}>Cancel</Button>
        </div>
      </Dialog>
    </div>
  );
}

function Detail({ a }: { a: ApprovalRow }) {
  const now = useNow(30_000);
  const left = untilLabel(a.expires_at, now);
  const open = a.status === 'pending' && !!left;
  return (
    <>
      <Card className="flex flex-col gap-1">
        <p className="flex flex-wrap items-center gap-2"><Badge tone="acc">{KIND_LABEL[a.kind]}</Badge><ApprovalBadge a={a} now={now} /></p>
        <p className="text-lg font-semibold">{a.title}</p>
        <p className="text-mut">
          Asked {age(a.created_at)} ago{a.status === 'pending' ? (left ? ` · expires in ${left}` : ' · expired') : ''} ·{' '}
          <Link to={`/jobs?job=${encodeURIComponent(a.job_key)}`}>Open the job</Link>
        </p>
      </Card>
      <Screenshot a={a} />
      {a.body && (
        <section aria-label="Details" className="flex flex-col gap-2">
          <h2 className="text-lg font-semibold">{a.kind === 'submit' ? 'Summary' : 'Details'}</h2>
          <pre className="max-h-[32rem] overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-line bg-card p-3 font-sans">{a.body}</pre>
        </section>
      )}
      <section aria-label="Reply" className="flex flex-col gap-2">
        {open ? <Controls a={a} /> : <Answered a={a} />}
      </section>
    </>
  );
}

export function ApprovalDetail() {
  const id = Number(useParams().id);
  const q = useApproval(id);
  return (
    <Page title="Approval" actions={<Link to="/inbox">Back to Inbox</Link>}>
      <Loaded q={q}>{(a) => a ? <Detail key={a.id} a={a} />
        : <EmptyState title="Approval not found">It may belong to another account, or it was removed.</EmptyState>}</Loaded>
    </Page>
  );
}
