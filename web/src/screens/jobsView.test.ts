import { describe, expect, it } from 'vitest';
import { canAct } from './jobsView';

describe('canAct mirrors the SQL transition guards', () => {
  it('offers on an applied job only what the database accepts', () => {
    for (const a of ['applied', 'skip', 'manual', 'ready'] as const) expect(canAct('applied', a)).toBe(false);
    expect(canAct(' Applying ', 'skip')).toBe(false);
  });
  it('allows the usual moves', () => {
    expect(canAct('ready', 'applied')).toBe(true);
    expect(canAct('ready', 'skip')).toBe(true);
    expect(canAct('ready', 'manual')).toBe(true);
    expect(canAct('ready', 'ready')).toBe(false);
    expect(canAct('manual', 'ready')).toBe(true);
    expect(canAct('needs_human', 'ready')).toBe(true);
    expect(canAct('rated', 'skip')).toBe(true);
  });
});
