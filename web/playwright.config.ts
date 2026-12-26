import { existsSync, readFileSync } from 'node:fs';
import { defineConfig, devices } from '@playwright/test';

// CI builds once (VITE_FAKE_BACKEND=1) before this runs. A local run reuses dist only if it is a fake-backend build
// (its CSP names no Supabase origin); otherwise it builds one.
const headers = existsSync('dist/_headers') ? readFileSync('dist/_headers', 'utf8') : '';
const reuse = existsSync('dist/index.html') && /connect-src 'self';/.test(headers);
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
