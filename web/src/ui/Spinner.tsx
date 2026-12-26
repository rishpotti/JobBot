import { cn } from './cn';

export function Spinner({ label = 'Loading', className }: { label?: string; className?: string }) {
  return (
    <span role="status" className={cn('inline-flex items-center gap-2 text-mut', className)}>
      <span aria-hidden="true" className="size-4 rounded-full border-2 border-line border-t-acc" style={{ animation: 'spin 0.8s linear infinite' }} />
      <span>{label}…</span>
    </span>
  );
}
