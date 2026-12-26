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
