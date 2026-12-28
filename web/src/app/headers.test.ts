import { describe, expect, it } from 'vitest';
import { buildCsp, checkPublicEnv, headersFile, preconnectOrigin } from '../../headers';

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

describe('preconnectOrigin', () => {
  it('is the origin already allowed in connect-src, and nothing when there is no Supabase URL', () => {
    expect(preconnectOrigin('https://abc.supabase.co/rest/v1?x=1')).toBe('https://abc.supabase.co');
    expect(buildCsp('https://abc.supabase.co')).toContain(`connect-src 'self' ${preconnectOrigin('https://abc.supabase.co')} `);
    expect(preconnectOrigin('')).toBeNull();
    expect(preconnectOrigin('javascript:alert(1)')).toBeNull();
  });
});

describe('checkPublicEnv', () => {
  const jwt = (role: string) => `h.${btoa(JSON.stringify({ role })).replace(/=+$/, '')}.s`;
  const url = 'https://abc.supabase.co';
  it('accepts publishable and anon keys', () => {
    expect(checkPublicEnv(url, 'sb_publishable_abc')).toBeNull();
    expect(checkPublicEnv(url, jwt('anon'))).toBeNull();
    expect(checkPublicEnv('http://localhost:54321', 'sb_publishable_abc')).toBeNull();
  });
  it('refuses secret keys, other roles, odd keys and odd urls without printing the value', () => {
    for (const k of ['sb_secret_zzz', jwt('service_role'), 'plain-string', 'a.b.c']) {
      const msg = checkPublicEnv(url, k);
      expect(msg).toBeTruthy();
      expect(msg).not.toContain(k);
    }
    expect(checkPublicEnv('https://evil.example.com', 'sb_publishable_a')).toBeTruthy();
    expect(checkPublicEnv('http://abc.supabase.co', 'sb_publishable_a')).toBeTruthy();
    expect(checkPublicEnv('nope', 'sb_publishable_a')).toBeTruthy();
  });
});
