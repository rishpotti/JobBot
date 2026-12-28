import { expect, test, type Page } from '@playwright/test';

// How fast the job drawer opens, on the fake backend with a 150 ms round trip per call (`?latency=150`, fake builds only).
// Timing is taken in the page: from the click to the drawer showing the job's company, status and action buttons.
const LATENCY = 150;

async function openJobs(page: Page) {
  await page.goto(`/?latency=${LATENCY}`);
  await page.getByLabel('Email').fill('demo@example.com');
  await page.getByLabel('Password').fill('demo-password');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.getByLabel('6-digit code').fill('123456');
  await page.getByRole('button', { name: 'Verify' }).click();
  await page.getByRole('navigation', { name: 'Main', exact: true }).getByRole('link', { name: /^Jobs/ }).click();
  await expect(page.locator('button[data-row-key]').first()).toBeVisible();
  await page.waitForTimeout(1500); // the idle prefetch of the top rows has run
}

/** The very first open pays for the browser compiling the dialog code; measure the opens after it. */
async function warmUp(page: Page) {
  await openAt(page, 0);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toBeHidden();
}

const calls = (page: Page) => page.evaluate(() => (window as unknown as { __jobbotFake: { calls: { method: string }[] } }).__jobbotFake.calls.map((c) => c.method));

/** Click row `index`; resolve with ms until the drawer shows the company, the status pill and the actions. */
function openAt(page: Page, index: number) {
  return page.evaluate((i) => new Promise<{ ms: number; company: string }>((resolve) => {
    const btn = document.querySelectorAll<HTMLElement>('button[data-row-key]')[i] as HTMLElement;
    const company = btn.querySelector('.font-semibold')?.textContent ?? '';
    const t0 = performance.now();
    const check = () => {
      const d = document.querySelector('[role="dialog"]');
      if (d?.textContent?.includes(company) && d.querySelector('[role="group"][aria-label="Actions"] button')) {
        obs.disconnect();
        requestAnimationFrame(() => resolve({ ms: performance.now() - t0, company }));
        return true;
      }
      return false;
    };
    const obs = new MutationObserver(check);
    obs.observe(document.body, { childList: true, subtree: true, characterData: true });
    btn.click();
    check();
  }), index);
}

test('a job that was not prefetched: header and actions at once, one request for the rest', async ({ page }) => {
  await openJobs(page);
  await warmUp(page);
  const rows = await page.locator('button[data-row-key]').count();
  expect(rows).toBeGreaterThan(12);
  const before = (await calls(page)).length;
  const { ms } = await openAt(page, 12);
  await expect(page.getByRole('dialog').getByText('Fit notes')).toBeVisible();
  await page.waitForTimeout(600);
  const made = (await calls(page)).slice(before);
  console.log(`[speed] not prefetched: header+actions ${ms.toFixed(1)} ms, requests: ${made.join(',')}`);
  expect(ms).toBeLessThan(LATENCY * 0.5); // not waiting for the round trip
  expect(made).toEqual(['getJobDetail']);
  // description, documents: from the same call, no more requests
  await page.getByRole('button', { name: 'Show description' }).click();
  await expect(page.getByRole('dialog').getByText('is hiring a')).toBeVisible();
  expect((await calls(page)).slice(before)).toEqual(['getJobDetail']);
});

test('a prefetched job (top rows, one batched request): zero requests to open', async ({ page }) => {
  await openJobs(page);
  await warmUp(page);
  const before = await calls(page);
  expect(before.filter((m) => m === 'getJobDetails')).toHaveLength(1);
  const { ms } = await openAt(page, 2);
  await expect(page.getByRole('dialog').getByText('Fit notes')).toBeVisible();
  await page.waitForTimeout(600);
  const after = await calls(page);
  console.log(`[speed] prefetched (batch): header+actions ${ms.toFixed(1)} ms, requests: ${after.length - before.length}`);
  expect(after.length - before.length).toBe(0);
  expect(ms).toBeLessThan(50);
});

test('resting the pointer on a row prefetches it: opening it costs nothing', async ({ page }) => {
  await openJobs(page);
  await warmUp(page);
  const row = page.locator('button[data-row-key]').nth(15);
  await row.scrollIntoViewIfNeeded();
  await page.waitForTimeout(500); // let the scroll settle: a real scroll cancels a pending prefetch
  await row.hover();
  await expect.poll(async () => (await calls(page)).filter((m) => m === 'getJobDetail').length, { timeout: LATENCY + 3000 }).toBe(1);
  const before = await calls(page);
  const { ms } = await openAt(page, 15);
  await expect(page.getByRole('dialog').getByText('Fit notes')).toBeVisible();
  await page.waitForTimeout(400);
  const after = await calls(page);
  console.log(`[speed] hover-prefetched: header+actions ${ms.toFixed(1)} ms, requests: ${after.length - before.length}`);
  expect(after.length - before.length).toBe(0);
});
