/** Security headers shared by the build step (dist/_headers, Cloudflare Pages format) and `vite preview`. */

export function supabaseOrigins(url: string): { https: string; wss: string } | null {
  try {
    const u = new URL(url);
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null;
    const wss = (u.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + u.host;
    return { https: u.origin, wss };
  } catch {
    return null;
  }
}

/** The Supabase API origin for `<link rel="preconnect">`, or null (no URL, or fake backend). The same origin as connect-src. */
export function preconnectOrigin(supabaseUrl: string): string | null {
  return supabaseOrigins(supabaseUrl)?.https ?? null;
}

export function buildCsp(supabaseUrl: string): string {
  const o = supabaseOrigins(supabaseUrl);
  const connect = ["'self'", ...(o ? [o.https, o.wss] : [])].join(' ');
  return [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    `connect-src ${connect}`,
    "manifest-src 'self'",
    "worker-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join('; ');
}

export function securityHeaders(supabaseUrl: string): Record<string, string> {
  return {
    'Content-Security-Policy': buildCsp(supabaseUrl),
    'Strict-Transport-Security': 'max-age=63072000; includeSubDomains',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=(), usb=()',
  };
}

export function headersFile(supabaseUrl: string): string {
  const h = securityHeaders(supabaseUrl);
  const lines = Object.entries(h).map(([k, v]) => `  ${k}: ${v}`);
  return [
    '/*',
    ...lines,
    '',
    '/sw.js',
    '  Cache-Control: no-cache',
    '',
    '/assets/*',
    '  Cache-Control: public, max-age=31536000, immutable',
    '',
  ].join('\n');
}

/** Problem with the public build values, or null. Never includes the values themselves. */
export function checkPublicEnv(url: string, key: string): string | null {
  try {
    const u = new URL(url);
    const local = u.protocol === 'http:' && (u.hostname === 'localhost' || u.hostname === '127.0.0.1');
    const hosted = u.protocol === 'https:' && u.hostname.endsWith('.supabase.co') && u.hostname.length > '.supabase.co'.length;
    if (!local && !hosted) return 'VITE_SUPABASE_URL must be an https *.supabase.co URL (or http localhost).';
  } catch {
    return 'VITE_SUPABASE_URL is not a valid URL.';
  }
  if (key.startsWith('sb_secret_')) return 'VITE_SUPABASE_PUBLISHABLE_KEY is a secret key. Use the publishable key.';
  if (key.startsWith('sb_publishable_')) return null;
  const parts = key.split('.');
  if (parts.length === 3) {
    try {
      const p = parts[1] as string;
      const json = atob(p.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(p.length / 4) * 4, '='));
      if ((JSON.parse(json) as { role?: unknown }).role === 'anon') return null;
      return 'VITE_SUPABASE_PUBLISHABLE_KEY is a JWT whose role is not anon. Use the publishable (anon) key.';
    } catch {
      return 'VITE_SUPABASE_PUBLISHABLE_KEY is not a readable JWT.';
    }
  }
  return 'VITE_SUPABASE_PUBLISHABLE_KEY must start with sb_publishable_ (or be the anon JWT).';
}
