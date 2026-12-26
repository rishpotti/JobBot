import { describe, expect, it } from 'vitest';
import { isScrapeMode } from './Health';

describe('isScrapeMode', () => {
  it('matches scraper modes as the pipeline logs them', () => {
    for (const m of ['ats', 'boards', 'lists', 'ats,boards', 'boards,lists,digest']) expect(isScrapeMode(m)).toBe(true);
    for (const m of ['digest', 'rate', 'rate-jobs', 'contacts', 'scrape']) expect(isScrapeMode(m)).toBe(false);
  });
});
