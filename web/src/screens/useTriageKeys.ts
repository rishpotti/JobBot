import { useEffect, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { JobAction, JobRow } from '../data/api';
import { useBackend } from '../data/backend';
import { prefetchJob, PREFETCH_INTENT_MS } from '../data/queries';
import { safeHttpUrl } from '../ui';
import { useJobActions } from './actions';

const KEY_ACTION: Record<string, JobAction> = { a: 'applied', x: 'skip', m: 'manual', r: 'ready' };

function typing(t: EventTarget | null): boolean {
  const el = t as HTMLElement | null;
  if (!el || !el.tagName) return false;
  return el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
}

const rowEl = (key: string) => document.querySelector<HTMLElement>(`[data-row-key="${CSS.escape(key)}"]`);

/**
 * Desktop keyboard triage over the rows currently listed (rows carry `data-row-key`).
 * j/k move focus, a/x/m/r act on the focused row, z undoes the last action, o opens the posting, / searches.
 * Ignored while typing or while a dialog (the drawer) is open. Enter opens the drawer natively (rows are buttons).
 */
export function useTriageKeys(rows: JobRow[], onSearch?: () => void) {
  const { act, undoLast } = useJobActions();
  const { data } = useBackend();
  const qc = useQueryClient();
  const ahead = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const rowsRef = useRef(rows);
  const cur = useRef<string | null>(null);
  const pending = useRef<{ key: string; next: string | null } | null>(null);
  const cb = useRef({ act, undoLast, onSearch });
  useEffect(() => { rowsRef.current = rows; cb.current = { act, undoLast, onSearch }; });

  useEffect(() => {
    const onFocusIn = (e: FocusEvent) => {
      const k = (e.target as HTMLElement | null)?.closest?.('[data-row-key]')?.getAttribute('data-row-key');
      if (k) cur.current = k;
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || typing(e.target)) return;
      if (document.querySelector('[role="dialog"]')) return;
      const list = rowsRef.current;
      const idx = list.findIndex((r) => r.job_key === cur.current);
      const row = idx >= 0 ? list[idx] : undefined;
      const k = e.key;
      if (k === 'j' || k === 'k') {
        const to = list[idx < 0 ? 0 : Math.max(0, Math.min(list.length - 1, idx + (k === 'j' ? 1 : -1)))];
        if (to) {
          e.preventDefault();
          rowEl(to.job_key)?.focus();
          // The row focus warms (focus handler) is the one just reached; also warm the next one in the direction of travel.
          const next = list[list.indexOf(to) + (k === 'j' ? 1 : -1)];
          clearTimeout(ahead.current);
          if (next) ahead.current = setTimeout(() => void prefetchJob(qc, data, next.job_key), PREFETCH_INTENT_MS * 2);
        }
      } else if (k === '/' && cb.current.onSearch) {
        e.preventDefault();
        cb.current.onSearch();
      } else if (k === 'z') {
        e.preventDefault();
        void cb.current.undoLast();
      } else if (row && k in KEY_ACTION) {
        e.preventDefault();
        const next = list[idx + 1] ?? list[idx - 1] ?? null;
        const mine = { key: row.job_key, next: next ? next.job_key : null };
        pending.current = mine;
        // Once the action has settled (it failed and rolled back, or the row stayed), the hand-off no longer applies.
        const settled = () => { if (pending.current === mine) pending.current = null; };
        void Promise.resolve(cb.current.act(row.job_key, KEY_ACTION[k] as JobAction, row.company)).then(settled, settled);
      } else if (row && k === 'o') {
        const url = safeHttpUrl(row.url);
        if (url) { e.preventDefault(); window.open(url, '_blank', 'noopener,noreferrer'); }
      }
    };
    document.addEventListener('focusin', onFocusIn);
    document.addEventListener('keydown', onKey);
    return () => { document.removeEventListener('focusin', onFocusIn); document.removeEventListener('keydown', onKey); clearTimeout(ahead.current); };
  }, [qc, data]);

  // A row that left the list after an action hands focus to its neighbour.
  useEffect(() => {
    const p = pending.current;
    if (!p || rows.some((r) => r.job_key === p.key)) return;
    pending.current = null;
    if (p.next) { cur.current = p.next; rowEl(p.next)?.focus(); }
  }, [rows]);
}
