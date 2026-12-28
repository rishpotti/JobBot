import { useState } from 'react';
import type { QuestionRow } from '../data/api';
import { errorMessage } from '../data/errors';
import { useAnswer, useApprovals, useJobs, useQuestions } from '../data/queries';
import { INPUT } from '../auth/AuthLayout';
import { Button, Card, EmptyState, useToast } from '../ui';
import { useJobActions } from './actions';
import { age } from './format';
import { ApprovalListItem } from './ApprovalDetail';
import { DrawerHost, Loaded, Page, useDrawerParam } from './parts';

function QuestionCard({ q }: { q: QuestionRow }) {
  const [text, setText] = useState('');
  const answer = useAnswer();
  const toast = useToast();
  const options = q.options.split('|').map((o) => o.trim()).filter(Boolean);
  // mutateAsync, not per-call callbacks: the card unmounts as soon as the optimistic update drops it.
  const save = async () => {
    const a = text.trim();
    if (!a) return;
    try {
      await answer.mutateAsync({ id: q.id, answer: a });
      toast.show({ message: `Answer saved for ${q.company}` });
    } catch (e) {
      toast.show({ message: errorMessage(e), tone: 'error' });
    }
  };
  return (
    <li>
      <Card className="flex flex-col gap-2">
        <p className="text-mut">{q.company} · asked {age(q.asked_at)} ago</p>
        <p className="font-semibold">{q.question}</p>
        {options.length > 0 && (
          <div role="group" aria-label="Options" className="flex flex-wrap gap-2">
            {options.map((o) => <Button key={o} aria-pressed={text === o} onClick={() => setText(o)}>{o}</Button>)}
          </div>
        )}
        <form className="flex flex-col gap-2 sm:flex-row" onSubmit={(e) => { e.preventDefault(); void save(); }}>
          <input aria-label={`Answer for ${q.company}: ${q.question}`} value={text} onChange={(e) => setText(e.target.value)}
            className={`${INPUT} flex-1`} placeholder="Your answer" />
          <Button type="submit" variant="primary" disabled={!text.trim() || answer.isPending}>Save answer</Button>
        </form>
      </Card>
    </li>
  );
}

export function Inbox() {
  const qs = useQuestions({ openOnly: true });
  const jobs = useJobs({ sections: ['needs'] });
  const drawer = useDrawerParam();
  const { act } = useJobActions();
  const approvals = useApprovals({ pendingOnly: true });
  const blocked = (jobs.data ?? []).filter((j) => j.section === 'needs' && !j.archived);
  return (
    <Page title="Inbox">
      <section aria-labelledby="ap-h" className="flex flex-col gap-2">
        <h2 id="ap-h" className="text-lg font-semibold">Approvals</h2>
        <Loaded q={approvals}>{(rows) => rows.length === 0
          ? <EmptyState title="Approvals are in the Claude app">Sessions started from here ask for your go, and any question, in the Claude app (Remote Control): open the session named “JobBot apply #…” or “JobBot tailor #…”.</EmptyState>
          : <ul aria-label="Approvals" className="flex flex-col gap-2">{rows.map((a) => <ApprovalListItem key={a.id} a={a} />)}</ul>}
        </Loaded>
      </section>
      <section aria-labelledby="q-h" className="flex flex-col gap-2">
        <h2 id="q-h" className="text-lg font-semibold">Questions</h2>
        <Loaded q={qs}>{(rows) => rows.length === 0
          ? <EmptyState title="No open questions">Applies add any question they cannot answer from your profile.</EmptyState>
          : <ul className="flex flex-col gap-2">{rows.map((q) => <QuestionCard key={q.id} q={q} />)}</ul>}
        </Loaded>
      </section>
      <section aria-labelledby="b-h" className="flex flex-col gap-2">
        <h2 id="b-h" className="text-lg font-semibold">Blocked jobs</h2>
        <Loaded q={jobs}>{() => blocked.length === 0
          ? <EmptyState title="No blocked jobs">Jobs that need you (accounts, CAPTCHAs, answers) are listed here.</EmptyState>
          : (
            <ul className="flex flex-col gap-2">
              {blocked.map((j) => (
                <li key={j.job_key}>
                  <Card className="flex flex-col gap-2">
                    <p><span className="font-semibold">{j.company}</span> · {j.title}</p>
                    <p className="text-err">Needs you: {j.needs_human_reason || 'no reason recorded'}</p>
                    <div className="flex flex-wrap gap-2">
                      <Button onClick={() => drawer.open(j.job_key)}>Details</Button>
                      <Button onClick={() => void act(j.job_key, 'ready', j.company)}>Back to ready</Button>
                      <Button onClick={() => void act(j.job_key, 'manual', j.company)}>Manual only</Button>
                      <Button onClick={() => void act(j.job_key, 'skip', j.company)}>Not interested</Button>
                    </div>
                  </Card>
                </li>
              ))}
            </ul>
          )}
        </Loaded>
      </section>
      <DrawerHost jobKey={drawer.jobKey} onClose={drawer.close} />
    </Page>
  );
}
