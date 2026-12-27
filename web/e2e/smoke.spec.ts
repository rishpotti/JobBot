import { expect, test } from '@playwright/test';

async function signIn(page: import('@playwright/test').Page) {
  await page.goto('/');
  await expect(page.getByRole('heading', { name: /sign in/i })).toBeVisible();
  await page.getByLabel('Email').fill('demo@example.com');
  await page.getByLabel('Password').fill('demo-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByLabel('6-digit code').fill('123456');
  await page.getByRole('button', { name: 'Verify' }).click();
}

test('desktop: sign in on the fake backend shows the shell and nav', async ({ page }) => {
  await signIn(page);
  const nav = page.getByRole('navigation', { name: 'Main', exact: true });
  await expect(nav).toBeVisible();
  for (const name of ['Today', 'Jobs', 'Inbox', 'Applied', 'Activity', 'Settings']) {
    await expect(nav.getByRole('link', { name: new RegExp(`^${name}`) })).toBeVisible();
  }
  await nav.getByRole('link', { name: /^Jobs/ }).click();
  await expect(page).toHaveURL(/\/jobs$/);
  await expect(page.getByRole('navigation', { name: 'Main (phone)' })).toBeHidden();
});

test('phone: bottom tabs are shown', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await signIn(page);
  const tabs = page.getByRole('navigation', { name: 'Main (phone)' });
  await expect(tabs).toBeVisible();
  await expect(tabs.getByRole('link')).toHaveCount(6);
  await expect(page.getByRole('navigation', { name: 'Main', exact: true })).toBeHidden();
});

test('service worker takes over at once: a release is not stuck waiting for every tab to close', async ({ request }) => {
  const sw = await (await request.get('/sw.js')).text();
  expect(sw).toMatch(/self\.skipWaiting\(\)/);
  expect(sw).toMatch(/clientsClaim\(\)/);
});

test('manifest link sends credentials, so the app installs behind Cloudflare Access', async ({ request }) => {
  const html = await (await request.get('/')).text();
  expect(html).toMatch(/<link rel="manifest" href="\/manifest\.webmanifest" crossorigin="use-credentials">/);
});
