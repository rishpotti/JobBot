import type { FormEvent, ReactNode } from 'react';
import { Button } from '../ui';
import { useAuth } from './AuthProvider';

export function AuthLayout({ title, intro, children, onSubmit, busy, error, submitLabel, footer }: {
  title: string; intro?: ReactNode; children: ReactNode; onSubmit: () => void; busy: boolean;
  error: string | null; submitLabel: string; footer?: ReactNode;
}) {
  const submit = (e: FormEvent) => { e.preventDefault(); if (!busy) onSubmit(); };
  return (
    <main className="grid min-h-full place-items-center p-4">
      <form onSubmit={submit} className="flex w-full max-w-sm flex-col gap-4 rounded-lg border border-line bg-card p-5">
        <h1 className="text-lg font-semibold text-acc">JobBot <span className="text-fg">· {title}</span></h1>
        {intro && <p className="text-mut">{intro}</p>}
        {children}
        {error && <p role="alert" className="text-err">{error}</p>}
        <Button type="submit" variant="primary" disabled={busy}>{busy ? 'Working…' : submitLabel}</Button>
        {footer}
      </form>
    </main>
  );
}

export const INPUT = 'min-h-11 w-full rounded-md border border-line bg-bg px-3 text-fg md:min-h-9';

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="flex flex-col gap-1"><span className="text-mut">{label}</span>{children}</label>;
}

export function SignOutButton({ scope = 'local', children }: { scope?: 'local' | 'global'; children: ReactNode }) {
  const { signOut } = useAuth();
  return <Button variant="ghost" onClick={() => void signOut(scope)}>{children}</Button>;
}
