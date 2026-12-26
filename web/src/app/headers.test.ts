import { describe, expect, it } from 'vitest';
import { buildCsp, headersFile } from '../../headers';

describe('security headers', () => {
  it('derives connect-src from the Supabase URL and keeps everything else on self', () => {
    const csp = buildCsp('https://abc.supabase.co');
    expect(csp).toContain("connect-src 'self' https://abc.supabase.co wss://abc.supabase.co");
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).not.toMatch(/unsafe-inline|unsafe-eval/);
  });

  it('falls back to self only (fake backend) and writes the Pages format', () => {
    expect(buildCsp('')).toContain("connect-src 'self';");
    const f = headersFile('https://abc.supabase.co');
    expect(f.startsWith('/*\n  Content-Security-Policy:')).toBe(true);
    expect(f).toContain('Referrer-Policy: no-referrer');
    expect(f).toContain('Strict-Transport-Security');
  });
});
