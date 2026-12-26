import type { ReactNode } from 'react';
import { cn } from './cn';

type Tone = 'neutral' | 'acc' | 'hot' | 'ok' | 'err';
const TONES: Record<Tone, string> = {
  neutral: 'border-line text-mut',
  acc: 'border-acc text-link',
  hot: 'border-hot text-hot',
  ok: 'border-ok text-ok',
  err: 'border-err text-err',
};

export function Badge({ tone = 'neutral', children, className }: { tone?: Tone; children: ReactNode; className?: string }) {
  return <span className={cn('inline-flex items-center rounded-full border px-2 text-xs leading-5 whitespace-nowrap', TONES[tone], className)}>{children}</span>;
}

/** Count bubble (nav badge). */
export function Count({ n, label }: { n: number; label: string }) {
  if (n <= 0) return null;
  return <span aria-label={`${n} ${label}`} className="ml-1 rounded-full bg-acc-solid px-1.5 text-xs leading-5 text-white">{n}</span>;
}

const STATUS: Record<string, { label: string; tone: Tone }> = {
  new: { label: 'New', tone: 'neutral' },
  rated: { label: 'Rated', tone: 'neutral' },
  ready: { label: 'Ready', tone: 'acc' },
  manual: { label: 'Manual', tone: 'acc' },
  needs_human: { label: 'Needs you', tone: 'err' },
  applying: { label: 'Applying', tone: 'hot' },
  applied: { label: 'Applied', tone: 'ok' },
  skip: { label: 'Not interested', tone: 'neutral' },
};

/** Status is always shown as text, never by colour alone. */
export function StatusPill({ status }: { status: string }) {
  const s = STATUS[status.trim().toLowerCase()] ?? { label: status || 'Unknown', tone: 'neutral' as Tone };
  return <Badge tone={s.tone}>{s.label}</Badge>;
}
