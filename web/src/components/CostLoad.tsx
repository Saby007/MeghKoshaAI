import { useEffect, useRef, useState } from 'react';
import { CheckCircle2, Circle, CircleAlert, CircleSlash, LoaderCircle, Play, RotateCcw, Square } from 'lucide-react';
import { cancelSync, getSync, startSync, type SyncRun, type SyncStatus, type TargetConnection } from '../manualApi';

const message = (failure: unknown) => failure instanceof Error ? failure.message : 'The request failed.';
const ACTIVE = ['queued', 'running', 'building'];
const HISTORY_CHOICES = [30, 60, 90, 180, 365];
const STEPS = ['Access check', 'Cost data', 'Verify and prepare', 'Build dashboard'] as const;

export function stepIndex(run: SyncRun): number {
  if (run.status === 'succeeded') return STEPS.length;
  return { queued: -1, validating: 0, planning: 1, cost: 1, reconciling: 2, assembling: 2, building: 3, ready: STEPS.length }[run.phase] ?? -1;
}

export const formatBytes = (value: number) => value >= 1024 ** 3 ? `${(value / 1024 ** 3).toFixed(2)} GB`
  : value >= 1024 ** 2 ? `${(value / 1024 ** 2).toFixed(1)} MB` : `${Math.round(value / 1024)} KB`;

export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600), minutes = Math.floor(total % 3600 / 60), rest = total % 60;
  return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${rest}s` : `${rest}s`;
}

function stepState(run: SyncRun, index: number): 'done' | 'active' | 'failed' | 'stopped' | 'pending' {
  const current = stepIndex(run);
  if (current > index) return 'done';
  if (current !== index) return 'pending';
  return run.status === 'failed' ? 'failed' : run.status === 'cancelled' ? 'stopped' : 'active';
}

const ICONS = {
  done: <CheckCircle2 size={18} aria-hidden />, failed: <CircleAlert size={18} aria-hidden />,
  stopped: <CircleSlash size={18} aria-hidden />, pending: <Circle size={18} aria-hidden />,
  active: <LoaderCircle className="spin" size={18} aria-hidden />,
};

function Capabilities({ run }: { run: SyncRun }) {
  const items = run.capabilities;
  if (!items) return null;
  const names: Record<string, string> = {
    authentication: 'Service principal sign-in', subscription: 'Subscription read',
    costQuery: 'Cost Management API', inventory: 'Inventory (Resource Graph)',
  };
  return <ul className="sync-capabilities" aria-label="Access checks">
    {Object.entries(items).map(([key, value]) => <li key={key} data-status={value.status}>
      {value.status === 'ok' ? <CheckCircle2 size={15} aria-hidden /> : <CircleAlert size={15} aria-hidden />}
      {' '}{names[key] ?? key}: {value.status === 'ok' ? 'OK' : value.status}
      {value.resources !== undefined && ` (${value.resources.toLocaleString()} resources)`}
      {value.detail && ` - ${value.detail}`}
    </li>)}
  </ul>;
}

export default function CostLoad({ connection, onReady }: { connection: TargetConnection | null; onReady: () => void }) {
  const [status, setStatus] = useState<SyncStatus | null>(null);
  const [history, setHistory] = useState(90);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const sawActive = useRef(false);
  const notified = useRef<string | null>(null);
  const ready = useRef(onReady);
  ready.current = onReady;
  const run = status?.run ?? null;
  const active = run !== null && ACTIVE.includes(run.status);

  useEffect(() => {
    const controller = new AbortController();
    getSync(controller.signal).then((value) => { if (!controller.signal.aborted) setStatus(value); })
      .catch((failure: unknown) => { if (!controller.signal.aborted) setError(message(failure)); });
    return () => controller.abort();
  }, [connection?.revision]);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const poll = setInterval(() => {
      getSync(controller.signal).then((value) => { if (!controller.signal.aborted) setStatus(value); })
        .catch((failure: unknown) => { if (!controller.signal.aborted) setError(message(failure)); });
    }, 3000);
    const clock = setInterval(() => setNow(Date.now()), 1000);
    return () => { controller.abort(); clearInterval(poll); clearInterval(clock); };
  }, [active, run?.runId]);

  useEffect(() => {
    if (active) sawActive.current = true;
    if (run?.status === 'succeeded' && sawActive.current && notified.current !== run.runId) {
      notified.current = run.runId;
      ready.current();
    }
  }, [active, run?.status, run?.runId]);

  async function act(action: () => Promise<SyncStatus>) {
    setBusy(true); setError(null);
    try { setStatus(await action()); setNow(Date.now()); }
    catch (failure) { setError(message(failure)); }
    finally { setBusy(false); }
  }

  const resumable = run?.status === 'failed' && run.error?.code === 'incomplete';
  const startLabel = !run ? 'Start first load' : run.status === 'succeeded' ? 'Refresh data now'
    : resumable ? 'Resume load' : 'Start again';
  const started = run?.startedAt ?? run?.createdAt;
  const finished = run && !active && run.completedAt ? Date.parse(run.completedAt) : now;
  const elapsed = started ? (finished - Date.parse(started)) / 1000 : 0;
  const canStart = Boolean(connection?.hasCredentials) && !busy && !active;

  return <section className="manual-card sync-card" aria-labelledby="sync-heading">
    <h2 id="sync-heading">2. Load cost data from Azure</h2>
    <p>The application reads cost data from the Azure Cost Management API with the Reader service principal above, one day at a time, up to yesterday. No export or file is needed.
      The first load runs in the background and can take from minutes to a few hours for large subscriptions; you can close this page and return.</p>
    {!connection?.hasCredentials && <p className="manual-notice">Save the subscription and the service principal credentials first. They are a manual step in section 1.</p>}
    {error && <p className="manual-error" role="alert">{error}</p>}
    <div className="manual-actions">
      {!active && <label className="sync-history" htmlFor="sync-history">History to load
        <select id="sync-history" value={history} onChange={(event) => setHistory(Number(event.target.value))} disabled={!canStart}>
          {HISTORY_CHOICES.map((days) => <option key={days} value={days}>Last {days} days</option>)}
        </select></label>}
      {!active && <button type="button" className="dark-button" disabled={!canStart}
        onClick={() => void act(() => startSync(history))}>{resumable ? <RotateCcw size={16} /> : <Play size={16} />} {startLabel}</button>}
      {active && <button type="button" className="ghost-button" disabled={busy} onClick={() => void act(cancelSync)}><Square size={15} /> Cancel load</button>}
      {status?.dashboard.ready && !active && <button type="button" className="ghost-button" onClick={() => ready.current()}>Open dashboard</button>}
    </div>
    {run && <div className="sync-status" data-status={run.status}>
      <p role="status" aria-live="polite" className="sync-headline"><strong>{run.label}</strong>
        {run.status === 'succeeded' && ` - data through ${run.dataThrough}`}</p>
      <progress max={100} value={run.progress} aria-label="Load progress" />
      <ol className="sync-steps">{STEPS.map((title, index) => {
        const state = stepState(run, index);
        return <li key={title} data-state={state}>{ICONS[state]} {title}
          {index === 1 && run.days.total > 0 && ` (${run.days.done}/${run.days.total} days)`}</li>;
      })}</ol>
      <Capabilities run={run} />
      <dl className="sync-metrics">
        <div><dt>Window</dt><dd>{run.window.start} to {run.window.end}</dd></div>
        <div><dt>Cost rows</dt><dd>{run.rows.toLocaleString()}</dd></div>
        <div><dt>Downloaded (compressed)</dt><dd>{formatBytes(run.bytes)}</dd></div>
        <div><dt>API calls</dt><dd>{run.apiCalls.toLocaleString()}{run.throttled ? `, ${run.throttled} throttled and retried` : ''}</dd></div>
        <div><dt>Elapsed</dt><dd>{formatDuration(elapsed)}{run.etaSeconds ? `, about ${formatDuration(run.etaSeconds)} left` : ''}</dd></div>
        {run.reconciledDays !== null && <div><dt>Cross-check</dt>
          <dd>{run.reconciledDays} of {(run.reconciledDays ?? 0) + (run.mismatchedDays ?? 0)} days match the Cost Management query totals{run.mismatchedDays ? `; ${run.mismatchedDays} differ (recent days may still change)` : ''}</dd></div>}
      </dl>
      {run.message && <p className="manual-notice">{run.message}</p>}
      {run.error && <p className="manual-error" role="alert"><strong>{run.error.code ?? 'Error'}:</strong> {run.error.message}</p>}
      {run.failedDays.length > 0 && <details open><summary>{run.failedDays.length} day(s) not loaded</summary>
        <ul>{run.failedDays.map((day) => <li key={day.date}>{day.date}: {day.error}</li>)}</ul></details>}
      {run.recentDays.length > 0 && <details><summary>Latest days processed</summary>
        <table className="sync-days"><thead><tr><th>Day</th><th>State</th><th>Rows</th><th>Azure report time</th></tr></thead>
          <tbody>{run.recentDays.map((day) => <tr key={day.date}><td>{day.date}</td><td>{day.state}</td>
            <td>{day.rows.toLocaleString()}</td><td>{day.seconds ? formatDuration(day.seconds) : '-'}</td></tr>)}</tbody></table></details>}
      <p className="sync-note">Data runs through {run.dataThrough}. Azure finalizes recent charges over several days, so the last {run.provisionalDays} days are provisional and are
        refreshed automatically {run.automatic ? '(this was an automatic daily refresh)' : 'every day'}.</p>
    </div>}
  </section>;
}
