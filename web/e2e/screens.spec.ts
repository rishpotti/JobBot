import { expect, test, type Page } from '@playwright/test';

async function signIn(page: Page, path = '/') {
  await page.goto(path);
  await page.getByLabel('Email').fill('demo@example.com');
  await page.getByLabel('Password').fill('demo-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByLabel('6-digit code').fill('123456');
  await page.getByRole('button', { name: 'Verify' }).click();
}

test('desktop: triage a job with the keyboard, then undo', async ({ page }) => {
  await signIn(page, '/jobs?section=ready');
  const list = page.getByRole('list', { name: 'Jobs' });
  await expect(list).toBeVisible();
  const before = await list.getByRole('button').count();
  await page.keyboard.press('j');
  const focused = list.getByRole('button').first();
  await expect(focused).toBeFocused();
  const company = (await focused.locator('span.font-semibold').first().textContent()) ?? '';
  await page.keyboard.press('x');
  await expect(page.getByText(`${company}: Marked not interested`)).toBeVisible();
  await expect(list.getByRole('button')).toHaveCount(before - 1);
  await page.getByRole('button', { name: 'Undo' }).click();
  await expect(list.getByRole('button')).toHaveCount(before);
  // Enter opens the drawer; keys are ignored while it is open
  await list.getByRole('button').first().focus();
  await page.keyboard.press('Enter');
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('x');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(list.getByRole('button')).toHaveCount(before); // x did nothing behind the drawer
});

test('desktop: answer a question in the inbox', async ({ page }) => {
  await signIn(page, '/inbox');
  await page.getByLabel(/Answer for Oscorp/).fill('Yes');
  await page.getByRole('button', { name: 'Save answer' }).first().click();
  await expect(page.getByText('Answer saved for Oscorp')).toBeVisible();
  await expect(page.getByLabel(/Answer for Oscorp/)).toHaveCount(0);
});

test('phone: tabs navigate between screens and cards open the drawer', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await signIn(page);
  const tabs = page.getByRole('navigation', { name: 'Main (phone)' });
  await expect(page.getByRole('heading', { name: 'Today' })).toBeVisible();
  await tabs.getByRole('link', { name: /^Jobs/ }).click();
  await expect(page.getByRole('heading', { name: 'Jobs' })).toBeVisible();
  await page.getByRole('list', { name: 'Jobs' }).getByRole('button').first().click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Not interested' })).toBeVisible();
  await page.keyboard.press('Escape');
  await tabs.getByRole('link', { name: /^Inbox/ }).click();
  await expect(page.getByRole('heading', { name: 'Questions' })).toBeVisible();
  await tabs.getByRole('link', { name: /^Activity/ }).click();
  await expect(page.getByText(/Last scraper run/)).toBeVisible();
});

test('desktop: approve Go on the seeded submit approval through the confirm dialog', async ({ page }) => {
  await signIn(page, '/inbox');
  await expect(page.getByRole('heading', { name: 'Approvals' })).toBeVisible();
  await page.getByRole('link', { name: /Northwind Labs: ML Engineer/ }).click();
  await expect(page.getByRole('img', { name: /Screenshot of the filled application form/ })).toBeVisible();
  await page.getByRole('button', { name: 'Go', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByText(/Submit the application to Northwind Labs/)).toBeVisible();
  await dialog.getByRole('button', { name: 'Yes, submit' }).click();
  await expect(page.getByText(/Answered: Go/)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Go', exact: true })).toHaveCount(0);
});

test('phone: queue Apply (1) from Select mode and see it in Activity', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await signIn(page, '/jobs?section=ready');
  await page.getByRole('button', { name: 'Select' }).click();
  await page.getByRole('checkbox', { name: /^Select / }).first().check();
  await page.getByRole('button', { name: 'Apply (1)' }).click();
  await expect(page.getByText(/Queued: apply to 1 job/)).toBeVisible();
  await page.getByRole('navigation', { name: 'Main (phone)' }).getByRole('link', { name: /^Activity/ }).click();
  await expect(page.getByRole('heading', { name: 'Activity' })).toBeVisible();
  const queue = page.getByRole('list', { name: 'Commands' });
  await expect(queue.getByRole('listitem').first()).toContainText('queued');
  await expect(queue.getByRole('listitem').first()).toContainText('Apply');
});
