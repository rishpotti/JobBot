import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Button } from './Button';
import { cn } from './cn';

export interface ToastOptions {
  message: string;
  tone?: 'info' | 'error';
  /** Undo (or any single) action; the toast stays long enough to use it. */
  action?: { label: string; onAction: () => void };
  durationMs?: number;
}
interface ToastItem extends ToastOptions { id: number }
interface ToastApi { show(t: ToastOptions): number; dismiss(id: number): void }

const Ctx = createContext<ToastApi | null>(null);

export function useToast(): ToastApi {
  const c = useContext(Ctx);
  if (!c) throw new Error('ToastProvider missing');
  return c;
}

const MAX = 3;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const next = useRef(1);
  const dismiss = useCallback((id: number) => setItems((l) => l.filter((t) => t.id !== id)), []);
  const show = useCallback((t: ToastOptions) => {
    const id = next.current++;
    setItems((l) => [...l, { ...t, id }].slice(-MAX));
    return id;
  }, []);
  const api = useMemo(() => ({ show, dismiss }), [show, dismiss]);
  return (
    <Ctx.Provider value={api}>
      {children}
      <div aria-live="polite" className="pointer-events-none fixed inset-x-0 bottom-16 z-50 flex flex-col items-center gap-2 px-3 md:bottom-4">
        {items.map((t) => <ToastView key={t.id} item={t} onDismiss={dismiss} />)}
      </div>
    </Ctx.Provider>
  );
}

function ToastView({ item, onDismiss }: { item: ToastItem; onDismiss: (id: number) => void }) {
  useEffect(() => {
    const h = setTimeout(() => onDismiss(item.id), item.durationMs ?? (item.action ? 8000 : 5000));
    return () => clearTimeout(h);
  }, [item, onDismiss]);
  return (
    <div role={item.tone === 'error' ? 'alert' : 'status'}
      className={cn('pointer-events-auto flex w-full max-w-md items-center gap-3 rounded-lg border bg-card px-3 py-2 shadow-lg',
        item.tone === 'error' ? 'border-err' : 'border-line')}>
      <span className="flex-1">{item.message}</span>
      {item.action && (
        <Button variant="ghost" className="text-link"
          onClick={() => { item.action?.onAction(); onDismiss(item.id); }}>{item.action.label}</Button>
      )}
      <Button variant="ghost" aria-label="Dismiss" onClick={() => onDismiss(item.id)}>×</Button>
    </div>
  );
}
