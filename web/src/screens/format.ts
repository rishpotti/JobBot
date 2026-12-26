/** Current time (one place to read the clock, so render code stays free of direct impure calls). */
export const nowMs = () => Date.now();

/** "2d", "5h", "just now"; empty for a missing or invalid date. */
export function age(iso: string | null | undefined, now: number = Date.now()): string {
  const t = iso ? Date.parse(iso) : NaN;
  if (Number.isNaN(t)) return '';
  const m = Math.max(0, Math.round((now - t) / 60_000));
  if (m < 2) return 'just now';
  if (m < 90) return `${m}m`;
  const h = Math.round(m / 60);
  if (h < 36) return `${h}h`;
  return `${Math.round(h / 24)}d`;
}

export function dateOnly(iso: string | null | undefined): string {
  const t = iso ? Date.parse(iso) : NaN;
  return Number.isNaN(t) ? '' : new Date(t).toISOString().slice(0, 10);
}

export function salary(min: string, max: string, cur: string): string {
  const f = (s: string) => { const n = Number(s); return n ? `${Math.round(n / 1000)}k` : ''; };
  const [a, b] = [f(min), f(max)];
  if (!a && !b) return '';
  return `${cur ? cur + ' ' : ''}${a && b ? `${a} to ${b}` : a || b}`;
}

/** Monday (UTC) of the week containing `t`, as YYYY-MM-DD. */
export function weekStart(t: number): string {
  const d = new Date(t);
  const day = (d.getUTCDay() + 6) % 7;
  return new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() - day)).toISOString().slice(0, 10);
}
