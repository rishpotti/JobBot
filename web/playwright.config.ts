import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { defineConfig, devices } from '@playwright/test';

// CI builds once (VITE_FAKE_BACKEND=1) before this runs. A local run reuses dist only if it is a fake-backend build
// (its CSP names no Supabase origin) newer than the sources; otherwise it builds one.
const headers = existsSync('dist/_headers') ? readFileSync('dist/_headers', 'utf8') : '';
const newest = (dir: string): number => readdirSync(dir, { withFileTypes: true }).reduce((m, e) => {
  const p = `${dir}/${e.name}`;
  return Math.max(m, e.isDirectory() ? newest(p) : statSync(p).mtimeMs);
}, 0);
const sources = ['src', 'public', 'index.html', 'vite.config.ts', 'headers.ts', 'package.json'].filter(existsSync);
const srcTime = Math.max(0, ...sources.map((p) => (statSync(p).isDirectory() ? newest(p) : statSync(p).mtimeMs)));
// Reuse only a fake-backend dist that is newer than every source file (otherwise a local run would test stale code).
const reuse = existsSync('dist/index.html') && /connect-src 'self';/.test(headers)
  && statSync('dist/index.html').mtimeMs >= srcTime;
const preview = 'npx vite preview --host 127.0.0.1 --port 4174 --strictPort';

// Runs against the production build with the in-memory fake backend (no network, no credentials).
export default defineConfig({
  testDir: 'e2e',
  fullyParallel: true,
  reporter: process.env.CI ? [['html', { open: 'never' }], ['list']] : 'list',
  use: { baseURL: 'http://127.0.0.1:4174', trace: 'retain-on-failure' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: reuse ? preview : `npm run build && ${preview}`,
    url: 'http://127.0.0.1:4174',
    reuseExistingServer: !process.env.CI,
    timeout: 180_000,
    env: { VITE_FAKE_BACKEND: '1' },
  },
});
