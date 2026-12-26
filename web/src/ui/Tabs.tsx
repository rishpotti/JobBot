import { useRef, type KeyboardEvent, type ReactNode } from 'react';
import { cn } from './cn';

export interface TabDef { id: string; label: ReactNode }

/** Controlled, keyboard-accessible tab list (arrow keys, Home, End). Render the panel yourself with `aria-labelledby`. */
export function Tabs({ tabs, value, onChange, label, className }:
  { tabs: TabDef[]; value: string; onChange: (id: string) => void; label: string; className?: string }) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const move = (e: KeyboardEvent, i: number) => {
    const n = tabs.length;
    const j = e.key === 'ArrowRight' ? (i + 1) % n : e.key === 'ArrowLeft' ? (i - 1 + n) % n : e.key === 'Home' ? 0 : e.key === 'End' ? n - 1 : -1;
    if (j < 0) return;
    e.preventDefault();
    const t = tabs[j];
    if (t) { onChange(t.id); refs.current[j]?.focus(); }
  };
  return (
    <div role="tablist" aria-label={label} className={cn('flex gap-1 border-b border-line', className)}>
      {tabs.map((t, i) => (
        <button key={t.id} ref={(el) => { refs.current[i] = el; }} role="tab" id={`tab-${t.id}`} type="button"
          aria-selected={t.id === value} tabIndex={t.id === value ? 0 : -1}
          onClick={() => onChange(t.id)} onKeyDown={(e) => move(e, i)}
          className={cn('min-h-11 cursor-pointer border-b-2 px-3 md:min-h-9', t.id === value ? 'border-acc text-fg' : 'border-transparent text-mut hover:text-fg')}>
          {t.label}
        </button>
      ))}
    </div>
  );
}
