/// <reference types="vitest/config" />
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig, loadEnv, type Plugin } from 'vite';
import { VitePWA } from 'vite-plugin-pwa';
import { checkPublicEnv, headersFile, preconnectOrigin, securityHeaders, supabaseOrigins } from './headers.ts';

const pkg = JSON.parse(readFileSync(resolve(process.cwd(), 'package.json'), 'utf8')) as { version: string };

export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, process.cwd(), 'VITE_');
  const fake = env.VITE_FAKE_BACKEND === '1' || mode === 'demo';
  const url = env.VITE_SUPABASE_URL ?? '';
  const isTest = mode === 'test' || !!process.env.VITEST;

  if (command === 'build' && !fake && !isTest) {
    if (!url) {
      throw new Error(
        'VITE_SUPABASE_URL is missing. Run `python -m scripts.web_env` (writes web/.env.local) or set it in the ' +
          'environment. For a build against the in-memory demo backend set VITE_FAKE_BACKEND=1.',
      );
    }
    if (!supabaseOrigins(url)) throw new Error('VITE_SUPABASE_URL is not a valid http(s) URL.');
    if (!env.VITE_SUPABASE_PUBLISHABLE_KEY) throw new Error('VITE_SUPABASE_PUBLISHABLE_KEY is missing.');
    const bad = checkPublicEnv(url, env.VITE_SUPABASE_PUBLISHABLE_KEY);
    if (bad) throw new Error(bad);
  }

  const headersPlugin: Plugin = {
    name: 'jobbot-headers',
    configurePreviewServer(server) {
      const h = securityHeaders(url);
      server.middlewares.use((_req, res, next) => {
        for (const [k, v] of Object.entries(h)) res.setHeader(k, v);
        next();
      });
    },
    closeBundle() {
      if (command !== 'build') return;
      writeFileSync(resolve(process.cwd(), 'dist', '_headers'), headersFile(url));
    },
  };

  // Open the connection to the Supabase API while the page loads (DNS + TLS is ~0.5 s cold on a phone). The origin is
  // the one already in the bundle and in connect-src; nothing else is added. Not for the fake backend (no network).
  const preconnectPlugin: Plugin = {
    name: 'jobbot-preconnect',
    transformIndexHtml() {
      const origin = fake ? null : preconnectOrigin(url);
      if (!origin) return [];
      return [
        { tag: 'link', attrs: { rel: 'preconnect', href: origin, crossorigin: '' }, injectTo: 'head-prepend' as const },
        { tag: 'link', attrs: { rel: 'dns-prefetch', href: origin }, injectTo: 'head-prepend' as const },
      ];
    },
  };

  return {
    plugins: [
      react(),
      preconnectPlugin,
      tailwindcss(),
      VitePWA({
        registerType: 'autoUpdate',
        injectRegister: 'script',
        // The site sits behind Cloudflare Access: the manifest request must carry the Access cookie
        // (crossorigin="use-credentials"), or it is redirected to the login and the phone cannot install the app.
        useCredentials: true,
        filename: 'sw.js',
        manifest: {
          name: 'JobBot',
          short_name: 'JobBot',
          description: 'Triage jobs, answer questions, watch the pipeline.',
          start_url: '/',
          scope: '/',
          display: 'standalone',
          background_color: '#0f0808',
          theme_color: '#0f0808',
          icons: [
            { src: '/icon-192.png', sizes: '192x192', type: 'image/png' },
            { src: '/icon-512.png', sizes: '512x512', type: 'image/png' },
            { src: '/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
          ],
        },
        // App shell: precache built assets. The only runtime route is page navigations (the 0.7 KB index.html), so
        // Supabase responses are never stored.
        workbox: {
          globPatterns: ['**/*.{js,css,html,svg,png,ico,webmanifest}'],
          // public/assets/404.html makes Cloudflare Pages answer a MISSING /assets/* file with a real 404 (client routes
          // keep the SPA fallback to index.html, as there is no top-level 404.html). Before, a file not yet on the edge
          // right after a release came back as index.html with 200, the install precached that HTML as the app's JS and
          // CSS (hashed names are never re-fetched), and the app was blank. Now such an install fails and is retried.
          globIgnores: ['assets/404.html'],
          // Renamed precache (was the default workbox-precache-v2-...): devices that cached the HTML-as-JS copy fetch
          // every file fresh once; cleanupOutdatedCaches deletes the old cache.
          cacheId: 'jobbot-v2',
          // Every precached file gets a revision, so the install always fetches it with cache: 'reload' (straight from
          // the network, refreshing the browser's HTTP cache). The plugin's default skipped revisions for hashed
          // assets/ files, and those fetches read the HTTP cache: a copy of index.html stored there under a CSS URL
          // during a release (the /assets/* rule marks responses immutable for a year) was precached again and again.
          dontCacheBustURLsMatching: /^$/,
          // Navigations go to the network first. With a cache-first shell (navigateFallback) an expired Cloudflare Access
          // session was invisible: the shell kept loading from the cache while every update check for sw.js was
          // redirected to the Access login, so the device stayed on an old build for days. Now an expired session shows
          // the Access login, and the fresh index.html brings the current build. Offline (or no answer within 3 s), the
          // last copy of that page or the precached shell is used.
          navigateFallback: null,
          runtimeCaching: [{
            urlPattern: ({ request }) => request.mode === 'navigate',
            handler: 'NetworkFirst',
            options: {
              cacheName: 'jobbot-pages',
              networkTimeoutSeconds: 3,
              cacheableResponse: { statuses: [200] },
              expiration: { maxEntries: 10 },
              precacheFallback: { fallbackURL: 'index.html' },
            },
          }],
          cleanupOutdatedCaches: true,
          // Web push handlers (public/push-sw.js): push + notificationclick.
          importScripts: ['push-sw.js'],
          // A new release takes over at once (next open or reload gets it); without these it waited until every
          // tab and the installed app were closed.
          skipWaiting: true,
          clientsClaim: true,
        },
      }),
      headersPlugin,
    ],
    define: {
      'import.meta.env.VITE_FAKE_BACKEND': JSON.stringify(fake ? '1' : ''),
      // Busts the on-device query cache (data/persist.ts) with every build.
      'import.meta.env.VITE_APP_BUILD': JSON.stringify(`${pkg.version}-${Date.now().toString(36)}`),
    },
    build: {
      sourcemap: false,
      target: 'es2022',
      rollupOptions: {
        output: {
          // Vendors in stable chunks: a release that changes only app code does not re-download them.
          manualChunks(id: string) {
            if (!id.includes('node_modules')) return undefined;
            if (/node_modules\/(react|react-dom|react-router|react-router-dom|scheduler)\//.test(id)) return 'vendor-react';
            if (id.includes('@supabase')) return 'vendor-supabase';
            if (id.includes('@tanstack')) return 'vendor-tanstack';
            return undefined;
          },
        },
      },
    },
    test: {
      environment: 'jsdom',
      setupFiles: ['./src/test/setup.ts'],
      include: ['src/**/*.test.{ts,tsx}'],
      globals: false,
    },
  };
});
