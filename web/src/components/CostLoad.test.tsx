// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import CostLoad, { formatBytes, formatDuration, stepIndex } from './CostLoad';
import { cancelSync, getSync, startSync, type SyncRun, type SyncStatus, type TargetConnection } from '../manualApi';

vi.mock('../manualApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../manualApi')>()),
  getSync: vi.fn(), startSync: vi.fn(), cancelSync: vi.fn(),
}));

const connection: TargetConnection = {
  revision: 2, subscriptionId: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', subscriptionName: 'Target',
  tenantId: 'dddddddd-dddd-dddd-dddd-dddddddddddd', clientId: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', hasCredentials: true,
};

function run(overrides: Partial<SyncRun> = {}): SyncRun {
  return {
    runId: 'run-1', status: 'running', phase: 'cost', label: 'Loading cost data: 37 of 90 days', progress: 36, automatic: false,
    createdAt: '2026-12-05T00:00:00Z', startedAt: '2026-12-05T00:00:05Z', completedAt: null, updatedAt: '2026-12-05T00:10:00Z',
    window: { start: '2026-09-06', end: '2026-12-04', days: 90 }, dataThrough: '2026-12-04', provisionalDays: 3,
    days: { total: 90, done: 37, failed: 0, empty: 0, running: 2, pending: 51 },
    rows: 5_400_000, bytes: 700 * 1024 ** 2, apiCalls: 412, throttled: 3, reconciledDays: null, mismatchedDays: null, etaSeconds: 900,
    capabilities: {
      authentication: { status: 'ok' }, subscription: { status: 'ok', name: 'Target' }, costQuery: { status: 'ok' },
      inventory: { status: 'ok', resources: 38_210 },
    },
    message: null, error: null, recentDays: [{ date: '2026-12-04', state: 'done', rows: 61_000, seconds: 184, error: null }], failedDays: [],
    ...overrides,
  };
}

const status = (value: SyncRun | null, ready = false): SyncStatus => ({
  configured: true, hasCredentials: true, subscriptionId: connection.subscriptionId,
  historyDays: { default: 90, min: 7, max: 395 }, run: value,
  dashboard: { ready, source: ready ? 'api' : null, coverage: null },
});

let container: HTMLDivElement;
let root: Root;
const onReady = vi.fn();

async function mount(value: TargetConnection | null = connection) {
  await act(async () => root.render(<CostLoad connection={value} onReady={onReady} />));
}
const button = (label: string) => [...container.querySelectorAll('button')].find((item) => item.textContent?.includes(label));

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  container = document.createElement('div'); document.body.appendChild(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); });

it('cannot start until the manual service-principal step is done', async () => {
  vi.mocked(getSync).mockResolvedValue({ ...status(null), hasCredentials: false });
  await mount({ ...connection, hasCredentials: false });
  expect(container.textContent).toContain('They are a manual step in section 1');
  expect(button('Start first load')!.disabled).toBe(true);
});

it('starts the first load, shows each step and live counters, then opens the dashboard once when done', async () => {
  vi.mocked(getSync).mockResolvedValueOnce(status(null));
  await mount();
  expect(button('Start first load')!.disabled).toBe(false);
  vi.mocked(startSync).mockResolvedValue(status(run({ status: 'queued', phase: 'queued', label: 'Queued; waiting for the background worker', progress: 1 })));
  await act(async () => { button('Start first load')!.click(); });
  expect(startSync).toHaveBeenCalledWith(90);
  expect(container.textContent).toContain('Queued; waiting for the background worker');
  expect(button('Cancel load')).toBeDefined();

  vi.mocked(getSync).mockResolvedValue(status(run()));
  await act(async () => { vi.advanceTimersByTime(3000); });
  expect(container.textContent).toContain('Loading cost data: 37 of 90 days');
  expect(container.textContent).toContain('Cost data (37/90 days)');
  expect(container.textContent).toContain((38_210).toLocaleString() + ' resources');
  expect(container.textContent).toContain((5_400_000).toLocaleString());
  expect(container.textContent).toContain('3 throttled and retried');
  expect(container.textContent).toContain('about 15m 0s left');
  expect(container.querySelector('progress')!.value).toBe(36);
  expect(container.querySelector('[data-state="active"]')!.textContent).toContain('Cost data');
  expect(onReady).not.toHaveBeenCalled();

  vi.mocked(getSync).mockResolvedValue(status(run({
    status: 'succeeded', phase: 'ready', label: 'Ready', progress: 100, completedAt: '2026-12-05T01:00:00Z',
    days: { total: 90, done: 90, failed: 0, empty: 0, running: 0, pending: 0 }, reconciledDays: 90, mismatchedDays: 0, etaSeconds: null,
  }), true));
  await act(async () => { vi.advanceTimersByTime(3000); });
  expect(container.textContent).toContain('data through 2026-12-04');
  expect(container.textContent).toContain('90 of 90 days match');
  expect(onReady).toHaveBeenCalledTimes(1);
  await act(async () => { vi.advanceTimersByTime(9000); });
  expect(onReady).toHaveBeenCalledTimes(1);
  expect(button('Refresh data now')).toBeDefined();
  expect(button('Open dashboard')).toBeDefined();
});

it('explains a failure, names the failing step and the days that could not load, and offers to resume', async () => {
  vi.mocked(getSync).mockResolvedValue(status(run({
    status: 'failed', phase: 'cost', label: 'Failed', progress: 70,
    days: { total: 90, done: 88, failed: 2, empty: 0, running: 0, pending: 0 },
    error: { code: 'incomplete', message: '2 of 90 days could not be loaded (first error: throttled). Select Resume to retry only those days.' },
    failedDays: [{ date: '2026-10-03', error: 'Azure took too long to generate the cost report.' }],
  })));
  await mount();
  expect(container.querySelector('[data-state="failed"]')!.textContent).toContain('Cost data');
  expect(container.querySelector('[data-state="done"]')!.textContent).toContain('Access check');
  expect(container.querySelector('[role="alert"]')!.textContent).toContain('Select Resume');
  expect(container.textContent).toContain('2026-10-03: Azure took too long');
  vi.mocked(startSync).mockResolvedValue(status(run()));
  await act(async () => { button('Resume load')!.click(); });
  expect(startSync).toHaveBeenCalledWith(90);
});

it('shows the real Azure sign-in error and does not offer resume for it', async () => {
  vi.mocked(getSync).mockResolvedValue(status(run({
    status: 'failed', phase: 'validating', label: 'Failed', progress: 3, days: { total: 90, done: 0, failed: 0, empty: 0, running: 0, pending: 0 },
    capabilities: { authentication: { status: 'failed' } },
    error: { code: 'authentication_failed', message: 'The service principal could not sign in. Azure error AADSTS53003.' }, recentDays: [],
  })));
  await mount();
  expect(container.querySelector('[role="alert"]')!.textContent).toContain('AADSTS53003');
  expect(container.querySelector('[data-state="failed"]')!.textContent).toContain('Access check');
  expect(button('Start again')).toBeDefined();
  expect(button('Resume load')).toBeUndefined();
});

it('cancels an active load', async () => {
  vi.mocked(getSync).mockResolvedValue(status(run()));
  await mount();
  vi.mocked(cancelSync).mockResolvedValue(status(run({ status: 'cancelled', phase: 'cancelled', label: 'Cancelled' })));
  await act(async () => { button('Cancel load')!.click(); });
  expect(cancelSync).toHaveBeenCalled();
  expect(container.textContent).toContain('Cancelled');
  expect(button('Start again')).toBeDefined();
});

it('formats sizes and durations and maps phases to steps', () => {
  expect(formatBytes(700 * 1024 ** 2)).toBe('700.0 MB');
  expect(formatBytes(2.5 * 1024 ** 3)).toBe('2.50 GB');
  expect(formatDuration(59)).toBe('59s');
  expect(formatDuration(3725)).toBe('1h 2m');
  expect(stepIndex(run({ phase: 'queued', status: 'queued' }))).toBe(-1);
  expect(stepIndex(run({ phase: 'building', status: 'building' }))).toBe(3);
  expect(stepIndex(run({ phase: 'ready', status: 'succeeded' }))).toBe(4);
});
