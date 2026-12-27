import { describe, expect, it } from 'vitest';
import { errorCount, isScrapeMode, runOutcome } from './Health';

describe('isScrapeMode', () => {
  it('matches scraper modes as the pipeline logs them', () => {
    for (const m of ['ats', 'boards', 'lists', 'ats,boards', 'boards,lists,digest']) expect(isScrapeMode(m)).toBe(true);
    for (const m of ['digest', 'rate', 'rate-jobs', 'contacts', 'scrape']) expect(isScrapeMode(m)).toBe(false);
  });
});

describe('runOutcome', () => {
  it('a scraper run with errors only had source errors; other error runs failed', () => {
    expect(runOutcome({ mode: 'ats', status: 'error' })).toBe('source_errors');
    expect(runOutcome({ mode: 'boards,lists', status: 'error' })).toBe('source_errors');
    expect(runOutcome({ mode: 'rating', status: 'error' })).toBe('failed');
    expect(runOutcome({ mode: 'contacts', status: 'error' })).toBe('failed');
    expect(runOutcome({ mode: 'ats', status: 'ok' })).toBe('ok');
  });
  it('counts the errors of one run', () => {
    expect(errorCount('')).toBe(0);
    expect(errorCount('ashby/x: 404; workable/y: 429')).toBe(2);
  });
});
