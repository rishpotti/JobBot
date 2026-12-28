import { expect, test } from '@playwright/test';

test('the service worker pulls in the push handlers and they ship as a plain file', async ({ request }) => {
  const sw = await (await request.get('/sw.js')).text();
  expect(sw).toMatch(/importScripts\([^)]*push-sw\.js/);
  const push = await (await request.get('/push-sw.js')).text();
  expect(push).toMatch(/addEventListener\('push'/);
  expect(push).toMatch(/addEventListener\('notificationclick'/);
});

test('Settings: notifications on this device turn on and off (demo backend)', async ({ page }) => {
  await page.goto('/');
  await page.getByLabel('Email').fill('demo@example.com');
  await page.getByLabel('Password').fill('demo-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByLabel('6-digit code').fill('123456');
  await page.getByRole('button', { name: 'Verify' }).click();
  await page.getByRole('navigation', { name: 'Main', exact: true }).getByRole('link', { name: /^Settings/ }).click();
  await expect(page.getByRole('heading', { name: 'Notifications on this device' })).toBeVisible();
  await page.getByRole('button', { name: 'Turn on notifications' }).click();
  await expect(page.getByText(/this device gets a notification/)).toBeVisible();
  await page.getByRole('button', { name: 'Turn off notifications' }).click();
  await expect(page.getByText('Off on this device.')).toBeVisible();
});
