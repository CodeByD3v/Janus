import { useEffect, useState } from 'react';

const statusOptions = ['', 'queued', 'running', 'completed', 'error'];

export default function CustomerDashboard({ apiKey, onSelectDebate, extraAction }) {
  const [overview, setOverview] = useState(null);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [refreshCount, setRefreshCount] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setOverview(null);
    setError('');
    if (!apiKey) return () => controller.abort();

    const query = new URLSearchParams({ limit: '50' });
    if (status) query.set('status', status);
    const options = { headers: { 'X-API-Key': apiKey }, signal: controller.signal };
    async function loadOverview() {
      const [summaryResponse, listResponse] = await Promise.all([
        fetch('/debates/summary', options),
        fetch(`/debates?${query}`, options),
      ]);
      const failure = [summaryResponse, listResponse].find((response) => !response.ok);
      if (failure) throw new Error(`Could not load debates (HTTP ${failure.status}).`);
      const [summary, list] = await Promise.all([summaryResponse.json(), listResponse.json()]);
      if (!controller.signal.aborted) setOverview({ summary, list });
    }

    loadOverview().catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message);
    });
    return () => controller.abort();
  }, [apiKey, status, refreshCount]);

  return (
    <div className="mx-auto max-w-[1340px] px-6 py-6">
      <header className="mb-6 flex items-center justify-between gap-4">
        <h1 className="text-2xl font-bold text-gray-900">Review Operations Overview</h1>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {extraAction}
          <button
            type="button"
            onClick={() => setRefreshCount((count) => count + 1)}
            disabled={!apiKey}
            className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm font-medium disabled:opacity-50"
          >
            Refresh
          </button>
        </div>
      </header>
      {!apiKey && <p className="text-sm text-gray-600">Enter your tenant API key in API Key Settings to view debates.</p>}
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      {apiKey && !overview && !error && <p role="status" className="text-sm text-gray-600">Loading debates…</p>}
      {overview && (
        <div className="mb-6 grid grid-cols-2 gap-4 sm:grid-cols-4">
          {[
            ['Total', overview.summary.total_debates],
            ['Queued', overview.summary.queued_debates],
            ['Running', overview.summary.running_debates],
            ['Completed', overview.summary.completed_debates],
          ].map(([label, value]) => (
            <div key={label} className="rounded-xl border border-gray-200 bg-white p-4 shadow-sm">
              <p className="text-xs font-medium text-gray-600">{label}</p>
              <p className="mt-1 text-2xl font-semibold">{value}</p>
            </div>
          ))}
        </div>
      )}
      {apiKey && (
        <section className="overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm">
          <header className="flex items-center justify-between gap-4 border-b border-gray-100 p-4">
            <h2 className="font-semibold">Debates</h2>
            <label className="flex items-center gap-2 text-sm">
              Status
              <select value={status} onChange={(event) => setStatus(event.target.value)} className="rounded-md border border-gray-200 p-1.5 capitalize">
                {statusOptions.map((option) => <option key={option} value={option}>{option || 'All statuses'}</option>)}
              </select>
            </label>
          </header>
          {overview && (
            <>
              {!overview.list.items.length && <p className="p-4 text-sm text-gray-600">No debates match this filter.</p>}
              <ul className="divide-y divide-gray-100">
                {overview.list.items.map((debate) => (
                  <li key={debate.id}>
                    <button
                      type="button"
                      onClick={() => onSelectDebate(debate.id)}
                      className="flex w-full flex-wrap items-center justify-between gap-3 p-4 text-left text-sm hover:bg-gray-50"
                    >
                      <span className="font-medium">
                        {debate.pr_repo || debate.repo_ref}{debate.pr_number ? ` · PR #${debate.pr_number}` : ''}
                        <span className="ml-2 font-mono text-xs text-gray-500">#{debate.id.slice(0, 8)}</span>
                      </span>
                      <span className="capitalize text-gray-600">{debate.status}</span>
                    </button>
                  </li>
                ))}
              </ul>
              {overview.list.total > overview.list.items.length && (
                <p className="border-t border-gray-100 p-4 text-sm text-gray-600">
                  Showing {overview.list.items.length} of {overview.list.total} debates.
                </p>
              )}
            </>
          )}
        </section>
      )}
    </div>
  );
}
