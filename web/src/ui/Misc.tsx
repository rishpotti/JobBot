import type { InputHTMLAttributes, ReactNode } from 'react';
import { cn, safeHttpUrl } from './cn';
import { Button } from './Button';

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="rounded border border-line bg-card px-1.5 font-mono text-xs text-mut">{children}</kbd>;
}

export function Checkbox({ label, className, ...rest }: Omit<InputHTMLAttributes<HTMLInputElement>, 'type'> & { label: string }) {
  return (
    <label className={cn('inline-flex min-h-11 cursor-pointer items-center gap-2 md:min-h-8', className)}>
      <input type="checkbox" className="size-5 accent-[var(--acc-solid)] md:size-4" {...rest} />
      <span>{label}</span>
    </label>
  );
}

export function Card({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('rounded-lg border border-line bg-card p-3', className)}>{children}</div>;
}

/** A list row: min 44 px tall on touch, `selected` for the keyboard cursor. */
export function ListRow({ children, selected, onClick, className }:
  { children: ReactNode; selected?: boolean; onClick?: () => void; className?: string }) {
  const cls = cn('flex min-h-11 w-full items-center gap-3 border-b border-line px-3 py-2 text-left',
    selected && 'bg-card outline outline-2 -outline-offset-2 outline-link', onClick && 'cursor-pointer hover:bg-card', className);
  return onClick
    ? <button type="button" onClick={onClick} className={cls} aria-current={selected || undefined}>{children}</button>
    : <div className={cls}>{children}</div>;
}

export function EmptyState({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex flex-col items-center gap-2 px-4 py-12 text-center">
      <h2 className="text-lg font-semibold">{title}</h2>
      {children && <p className="max-w-prose text-mut">{children}</p>}
      {action}
    </div>
  );
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex flex-col items-center gap-2 px-4 py-12 text-center">
      <h2 className="text-lg font-semibold text-err">Something went wrong</h2>
      <p className="max-w-prose text-mut">{message}</p>
      {onRetry && <Button onClick={onRetry}>Try again</Button>}
    </div>
  );
}

/** External link: http(s) only (else plain text), opens in a new tab without leaking opener or referrer. */
export function ExternalLink({ href, children, className }: { href: string | null | undefined; children: ReactNode; className?: string }) {
  const safe = safeHttpUrl(href);
  if (!safe) return <span className={className}>{children}</span>;
  return <a href={safe} target="_blank" rel="noopener noreferrer" className={cn('underline', className)}>{children}</a>;
}
