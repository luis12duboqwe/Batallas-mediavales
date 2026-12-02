import assert from 'node:assert/strict';
import { chromium } from '@playwright/test';

// Repeatable browser baseline: emulated mid-range mobile viewport and 3x CPU slowdown.
// These are CI guardrails, not certification on a physical target device.
const BASE_URL = process.env.E2E_BASE_URL || 'http://127.0.0.1:4173';
const MAX_P95_SELECTION_MS = 600;
const MAX_SINGLE_SELECTION_MS = 1200;
const MAX_JS_TRANSFER_BYTES = 1500 * 1024;
const MAX_HEAP_GROWTH_BYTES = 12 * 1024 * 1024;

const tiles = [];
for (let y = -7; y <= 7; y += 1) {
  for (let x = -7; x <= 7; x += 1) tiles.push({ x, y, type: 'plain' });
}

const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({
  viewport: { width: 390, height: 844 },
  reducedMotion: 'reduce',
  deviceScaleFactor: 2,
});
const page = await context.newPage();
const cdp = await context.newCDPSession(page);
const pageErrors = [];
let releaseCity;
const cityGate = new Promise((resolve) => { releaseCity = resolve; });
let heldCityRequests = 0;
page.on('pageerror', (error) => pageErrors.push(error.message));

const waitForExperienceReady = async () => {
  const intro = page.getByTestId('intro-animation');
  if (await intro.count()) await intro.waitFor({ state: 'detached', timeout: 10000 });
  const loading = page.getByTestId('loading-screen');
  await loading.waitFor({ state: 'attached', timeout: 1200 }).catch(() => {});
  if (await loading.count()) await loading.waitFor({ state: 'detached', timeout: 10000 });
};

const readHeap = async () => {
  await cdp.send('HeapProfiler.collectGarbage');
  const { metrics } = await cdp.send('Performance.getMetrics');
  const sample = metrics.find((metric) => metric.name === 'JSHeapUsedSize');
  assert.ok(sample, 'Chromium must expose JS heap measurements');
  return sample.value;
};

try {
  await cdp.send('Performance.enable');
  await cdp.send('Emulation.setCPUThrottlingRate', { rate: 3 });
  await page.route('**/map/tiles**', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ tiles }),
  }));

  // Deterministically delay the real city-list response until the map has
  // accepted a selection. No synthetic city data or authentication bypass.
  await page.route((url) => url.pathname.endsWith('/city/'), async (route) => {
    if (route.request().method() === 'GET') {
      heldCityRequests += 1;
      await cityGate;
    }
    await route.continue();
  });
  await page.goto(BASE_URL + '/login', { waitUntil: 'domcontentloaded' });
  await waitForExperienceReady();
  await page.locator('form input').nth(0).fill('g2_browser');
  await page.locator('form input').nth(1).fill('G2-Browser-Test-2026!');
  await page.locator('form button[type="submit"]').click();
  await page.waitForURL(BASE_URL + '/', { timeout: 20000 });
  await waitForExperienceReady();
  await page.locator('a[href="/map"]:visible').first().click();
  await page.waitForURL((url) => url.pathname === '/map', { timeout: 15000 });
  await waitForExperienceReady();
  await page.getByTestId('map-tile--7-7').waitFor({ state: 'visible', timeout: 15000 });
  await page.getByTestId('map-grid-panel').waitFor({ state: 'visible' });
  await page.locator('[data-testid="map-grid-panel"][aria-busy="false"]')
    .waitFor({ state: 'visible', timeout: 15000 });

  const mapTiles = page.locator('button[data-testid^="map-tile-"]');
  assert.equal(await mapTiles.count(), 225, 'Map must render 225 tiles for radius 7');
  assert.equal(await mapTiles.first().getAttribute('data-testid'), 'map-tile--7-7', 'Top-left tile ordering');
  assert.equal(await mapTiles.last().getAttribute('data-testid'), 'map-tile-7--7', 'Bottom-right tile ordering');

  const panel = page.getByTestId('map-grid-panel');
  assert.equal(await panel.getAttribute('data-city-origin-ready'), 'false',
    'City hydration must still be delayed during the regression');
  // Warm up with a real click; the first city response must not erase it.
  await page.getByTestId('map-tile-0-0').click();
  try {
    await page.getByTestId('map-details-panel').getByText('(0, 0)', { exact: true })
      .waitFor({ timeout: 15000 });
    await page.locator('[data-testid="map-tile-0-0"][aria-pressed="true"].ring-2')
      .waitFor({ state: 'visible', timeout: 15000 });
  } catch (error) {
    const state = await page.evaluate(() => ({
      busy: document.querySelector('[data-testid="map-grid-panel"]')?.getAttribute('aria-busy'),
      selected: [...document.querySelectorAll('button[data-testid^="map-tile-"][aria-pressed="true"]')]
        .map((tile) => tile.getAttribute('data-testid')),
      warmupPresent: Boolean(document.querySelector('[data-testid="map-tile-0-0"]')),
    }));
    console.error('G26 warm-up selection evidence:', JSON.stringify(state));
    throw error;
  }
  assert.ok(heldCityRequests > 0, 'The delayed real city request was exercised');
  releaseCity();
  await page.locator('[data-testid="map-grid-panel"][data-city-origin-ready="true"][aria-busy="false"]')
    .waitFor({ state: 'visible', timeout: 20000 });
  // Let city effects and the next paint opportunity settle, then assert that
  // the initial user action survived the actual asynchronous response.
  await page.evaluate(() => new Promise((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.getByTestId('map-tile-0-0').getAttribute('aria-pressed'), 'true',
    'Late city hydration must preserve the selected tile');
  assert.equal(await page.getByTestId('map-details-panel').getByText('(0, 0)', { exact: true }).count(), 1,
    'Late city hydration must preserve the selected coordinates');
  assert.match(await page.getByTestId('map-center').textContent(), /Centro:\s*\(0, 0\)/,
    'Late city hydration must not recenter after exploration');
  console.log('G26 delayed real city hydration preserved selection and center');
  const heapBefore = await readHeap();

  const durations = await page.evaluate(async (maxSelectionMs) => {
    const targets = [...document.querySelectorAll('button[data-testid^="map-tile-"]')];
    const panel = document.querySelector('[data-testid="map-grid-panel"]');
    if (!panel) throw new Error('Map scroll container is missing');
    const measurements = [];
    for (let i = 0; i < 24; i += 1) {
      const target = targets[(i * 37 + 11) % targets.length];
      // Scrolling is setup, not part of selection latency. Ensure the tile can
      // actually paint inside both the scroll panel and the mobile viewport.
      target.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
      await new Promise((resolve) => requestAnimationFrame(resolve));
      const bounds = target.getBoundingClientRect();
      const panelBounds = panel.getBoundingClientRect();
      const visible = bounds.left >= Math.max(0, panelBounds.left)
        && bounds.right <= Math.min(window.innerWidth, panelBounds.right)
        && bounds.top >= Math.max(0, panelBounds.top)
        && bounds.bottom <= Math.min(window.innerHeight, panelBounds.bottom);
      if (!visible) throw new Error('Map tile was not visible before the measured click');
      const startedAt = performance.now();
      target.click();
      // React may commit after more than two frames under CPU contention.
      // Measure the actual highlighted state and a subsequent paint opportunity,
      // not a fixed number of frames. A missing highlight still fails hard.
      const selected = () => target.isConnected
        && target.getAttribute('aria-pressed') === 'true'
        && target.classList.contains('ring-2');
      do {
        await new Promise((resolve) => requestAnimationFrame(resolve));
        if (selected()) {
          await new Promise((resolve) => requestAnimationFrame(resolve));
          if (selected()) break;
        }
      } while (performance.now() - startedAt < maxSelectionMs);
      const elapsed = performance.now() - startedAt;
      if (!selected() || elapsed > maxSelectionMs) {
        throw new Error('Visible map selection failed: ' + target.dataset.testid
          + '; elapsed=' + elapsed.toFixed(1) + 'ms; connected=' + target.isConnected
          + '; pressed=' + target.getAttribute('aria-pressed')
          + '; highlight=' + target.classList.contains('ring-2'));
      }
      measurements.push(elapsed);
    }
    return measurements;
  }, MAX_SINGLE_SELECTION_MS);

  const heapAfter = await readHeap();
  const sortedDurations = [...durations].sort((a, b) => a - b);
  const p95 = sortedDurations[Math.ceil(sortedDurations.length * 0.95) - 1];
  const heapGrowth = Math.max(0, heapAfter - heapBefore);
  const jsBytes = await page.evaluate(() => performance.getEntriesByType('resource')
    .filter((resource) => /\.js(?:\?|$)/.test(resource.name))
    .reduce((sum, resource) => sum + resource.transferSize, 0));

  assert.ok(p95 <= MAX_P95_SELECTION_MS, 'Map selection p95 ' + p95.toFixed(1) + 'ms exceeds ' + MAX_P95_SELECTION_MS + 'ms');
  assert.ok(jsBytes <= MAX_JS_TRANSFER_BYTES, 'JS transfer ' + jsBytes + 'B exceeds ' + MAX_JS_TRANSFER_BYTES + 'B');
  assert.ok(heapGrowth <= MAX_HEAP_GROWTH_BYTES, 'Map selection heap growth ' + heapGrowth + 'B exceeds ' + MAX_HEAP_GROWTH_BYTES + 'B');
  assert.deepEqual(pageErrors, [], 'Map journey must not throw errors');
  console.log('G26 BM-0085 passed: 225 tiles, mobile viewport, 3x CPU; p95 selection=' +
    p95.toFixed(1) + 'ms; JS transfer=' + (jsBytes / 1024).toFixed(1) +
    'KiB; post-GC selection heap growth=' + (heapGrowth / 1024 / 1024).toFixed(2) + 'MiB');
} finally {
  releaseCity();
  await browser.close();
}
