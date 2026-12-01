import React, { useState, useEffect } from 'react';
import { Server, Activity, ShieldAlert, Cpu, BarChart3, RefreshCw, ChevronRight } from 'lucide-react';

export default function AdminConsole({ apiKey, onSelectDebate }) {
  const [activeTab, setActiveTab] = useState('debates'); // 'debates' | 'health' | 'calibration'
  const [data, setData] = useState(null);
  const [tenantFilter, setTenantFilter] = useState('');
  const [error, setError] = useState('');
  const [refreshCount, setRefreshCount] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setData(null);
    setError('');
    if (!apiKey) return () => controller.abort();

    const query = new URLSearchParams({ limit: '100' });
    if (tenantFilter) query.set('tenant_id', tenantFilter);
    const url = activeTab === 'debates' ? `/admin/debates?${query}` : `/admin/${activeTab}`;

    async function loadAdminData() {
      const response = await fetch(url, {
        headers: { 'X-API-Key': apiKey },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Could not load operator data (HTTP ${response.status}).`);
      const result = await response.json();
      if (!controller.signal.aborted) setData({ tab: activeTab, result });
    }

    loadAdminData().catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message);
    });
    return () => controller.abort();
  }, [activeTab, tenantFilter, apiKey, refreshCount]);

  const debates = data?.tab === 'debates' ? data.result.items : [];
  const health = data?.tab === 'health' ? data.result : null;
  const calibration = data?.tab === 'calibration' ? data.result : null;

  return (
    <div className="max-w-[1240px] mx-auto px-4 py-6">
      {/* Header */}
      <div className="flex items-center justify-between mb-6">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-2xl font-bold text-gray-900 tracking-tight">Admin Console</h1>
            <span className="px-2.5 py-0.5 rounded text-xs font-semibold bg-gray-900 text-white uppercase tracking-wider">
              Operator
            </span>
          </div>
          <p className="text-sm text-gray-500 mt-0.5">Cross-tenant oversight, worker heartbeats, circuit breakers, and reviewer calibration.</p>
        </div>
        <button
          onClick={() => setRefreshCount((count) => count + 1)}
          disabled={!apiKey}
          className="flex items-center gap-2 px-3.5 py-2 rounded-lg border border-gray-200 text-xs font-medium text-gray-700 bg-white hover:bg-gray-50 transition-colors shadow-sm"
        >
          <RefreshCw className="w-3.5 h-3.5 text-gray-500" />
          Refresh Operator Data
        </button>
      </div>

      {/* Tabs Bar */}
      <div className="flex items-center gap-2 border-b border-gray-200 mb-6">
        <button
          onClick={() => setActiveTab('debates')}
          className={`px-4 py-2.5 text-xs font-semibold border-b-2 flex items-center gap-2 transition-all ${
            activeTab === 'debates'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-gray-500 hover:text-gray-800'
          }`}
        >
          <Server className="w-3.5 h-3.5" />
          Cross-Tenant Debates
        </button>
        <button
          onClick={() => setActiveTab('health')}
          className={`px-4 py-2.5 text-xs font-semibold border-b-2 flex items-center gap-2 transition-all ${
            activeTab === 'health'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-gray-500 hover:text-gray-800'
          }`}
        >
          <Activity className="w-3.5 h-3.5" />
          Worker & Infrastructure Health
        </button>
        <button
          onClick={() => setActiveTab('calibration')}
          className={`px-4 py-2.5 text-xs font-semibold border-b-2 flex items-center gap-2 transition-all ${
            activeTab === 'calibration'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-gray-500 hover:text-gray-800'
          }`}
        >
          <BarChart3 className="w-3.5 h-3.5" />
          Reviewer Calibration Metrics
        </button>
      </div>

      {!apiKey && <p className="mb-3 text-sm text-gray-600">Enter an operator API key in API Key Settings.</p>}
      {apiKey && !data && !error && <p role="status" className="mb-3 text-sm text-gray-600">Loading operator data…</p>}
      {error && <p role="alert" className="mb-3 text-sm text-red-700">{error}</p>}

      {/* Tab 1: Cross-Tenant Debates */}
      {activeTab === 'debates' && (
        <div className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
          <div className="p-4 border-b border-gray-200 flex items-center justify-between bg-gray-50/50">
            <div className="flex items-center gap-3">
              <span className="font-semibold text-sm text-gray-900">All Debates Across Tenants</span>
              <input
                type="text"
                value={tenantFilter}
                onChange={(e) => setTenantFilter(e.target.value)}
                placeholder="Filter by Tenant ID..."
                className="text-xs bg-white border border-gray-200 rounded-md px-3 py-1.5 font-mono text-gray-800 w-52 outline-none"
              />
            </div>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="bg-gray-50 border-b border-gray-200 text-gray-500 font-medium uppercase tracking-wider text-[11px]">
                <tr>
                  <th className="py-3 px-4">Debate ID</th>
                  <th className="py-3 px-4">Tenant ID</th>
                  <th className="py-3 px-4">Status</th>
                  <th className="py-3 px-4">Repository</th>
                  <th className="py-3 px-4">PR</th>
                  <th className="py-3 px-4">Verdict</th>
                  <th className="py-3 px-4 text-right">Created</th>
                  <th className="py-3 px-4"></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100 font-sans">
                {data?.tab === 'debates' && debates.length === 0 && (
                  <tr><td colSpan={8} className="p-4 text-gray-600">No debates match this filter.</td></tr>
                )}
                {debates.map((row) => (
                  <tr
                    key={row.id}
                    onClick={() => onSelectDebate(row.id)}
                    className="hover:bg-gray-50/80 cursor-pointer transition-colors"
                  >
                    <td className="py-3 px-4 font-mono font-bold text-gray-900">
                      #{row.id.substring(0, 8)}
                    </td>
                    <td className="py-3 px-4 font-mono text-gray-600">
                      {row.tenant_id || 'default'}
                    </td>
                    <td className="py-3 px-4">
                      <span className={`px-2.5 py-0.5 rounded-full text-xs font-medium ${
                        row.status === 'running' ? 'bg-blue-100 text-blue-700' :
                        row.status === 'completed' ? 'bg-emerald-100 text-emerald-700' : 'bg-gray-100 text-gray-700'
                      }`}>
                        {row.status}
                      </span>
                    </td>
                    <td className="py-3 px-4 font-medium text-gray-900">{row.repo_ref}</td>
                    <td className="py-3 px-4 font-mono">{row.pr_repo ? `#${row.pr_number}` : '—'}</td>
                    <td className="py-3 px-4 font-semibold text-gray-800">{row.reviewer_verdict || '—'}</td>
                    <td className="py-3 px-4 text-right font-mono text-gray-400">
                      {row.created_at ? new Date(row.created_at).toLocaleTimeString() : '—'}
                    </td>
                    <td className="py-3 px-4 text-right">
                      <ChevronRight className="w-4 h-4 text-gray-400 ml-auto" />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Tab 2: Health */}
      {activeTab === 'health' && health && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm">
              <span className="text-xs font-medium text-gray-500 uppercase tracking-wider">Overall System Status</span>
              <div className="mt-2 flex items-center gap-2">
                <span className={`w-3 h-3 rounded-full ${health.status === 'healthy' ? 'bg-emerald-600' : 'bg-red-600'}`}></span>
                <span className="text-xl font-bold text-gray-900 capitalize">{health.status}</span>
              </div>
            </div>
            <div className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm">
              <span className="text-xs font-medium text-gray-500 uppercase tracking-wider">Active Workers</span>
              <div className="mt-2 flex items-center justify-between">
                <span className="text-xl font-bold text-blue-600">{health.active_workers_count}</span>
                <Cpu className="w-5 h-5 text-blue-500" />
              </div>
            </div>
            <div className="bg-white border border-gray-200 rounded-xl p-5 shadow-sm">
              <span className="text-xs font-medium text-gray-500 uppercase tracking-wider">API Process Circuit Breaker</span>
              <div className="mt-2 flex items-center justify-between">
                <span className="text-xl font-bold text-emerald-600">{health.circuit_breaker_open ? 'Open' : 'Closed'}</span>
                <ShieldAlert className="w-5 h-5 text-emerald-500" />
              </div>
            </div>
          </div>

          {/* Workers Telemetry Table */}
          <div className="bg-white border border-gray-200 rounded-xl overflow-hidden shadow-sm">
            <div className="p-4 border-b border-gray-200 bg-gray-50/50">
              <h3 className="font-semibold text-sm text-gray-900">Worker heartbeats</h3>
            </div>
            <div className="p-4">
              <table className="w-full text-left text-xs font-sans">
                <thead className="bg-gray-50 text-gray-500 uppercase text-[11px] border-b border-gray-200">
                  <tr>
                    <th className="py-2.5 px-3">Worker ID</th>
                    <th className="py-2.5 px-3">Hostname</th>
                    <th className="py-2.5 px-3">PID</th>
                    <th className="py-2.5 px-3">Status</th>
                    <th className="py-2.5 px-3">Liveness</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {health.workers.length > 0 ? (
                    health.workers.map((w) => (
                      <tr key={w.worker_id}>
                        <td className="py-3 px-3 font-mono font-bold text-gray-900">{w.worker_id}</td>
                        <td className="py-3 px-3 font-mono text-gray-600">{w.hostname}</td>
                        <td className="py-3 px-3 font-mono text-gray-600">{w.pid}</td>
                        <td className="py-3 px-3">
                          <span className="px-2 py-0.5 rounded text-xs bg-blue-50 text-blue-700 font-medium">
                            {w.status}
                          </span>
                        </td>
                        <td className="py-3 px-3">
                          <span className={w.is_alive ? 'text-emerald-700' : 'text-gray-600'}>
                            {w.is_alive ? 'Alive' : 'Stale'}
                          </span>
                        </td>
                      </tr>
                    ))
                  ) : (
                    <tr><td colSpan={5} className="p-4 text-gray-600">No worker heartbeats available.</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}

      {/* Tab 3: Calibration */}
      {activeTab === 'calibration' && calibration && (
        <div className="bg-white border border-gray-200 rounded-xl p-6 shadow-sm">
          <h3 className="font-bold text-gray-900 text-base mb-4">Reviewer Verdict & Evidence Calibration Report</h3>
          <div className="grid grid-cols-1 md:grid-cols-4 gap-4 mb-6">
            <div className="p-4 rounded-lg bg-gray-50 border border-gray-100">
              <span className="text-xs text-gray-500 uppercase tracking-wider font-semibold">PASS Verdict Rate</span>
              <div className="text-2xl font-bold text-emerald-600 mt-1">
                {calibration.verdict_sample_size ? `${(calibration.pass_rate * 100).toFixed(1)}%` : '—'}
              </div>
            </div>
            <div className="p-4 rounded-lg bg-gray-50 border border-gray-100">
              <span className="text-xs text-gray-500 uppercase tracking-wider font-semibold">ISSUE_FOUND Rate</span>
              <div className="text-2xl font-bold text-red-600 mt-1">
                {calibration.verdict_sample_size ? `${(calibration.issue_found_rate * 100).toFixed(1)}%` : '—'}
              </div>
            </div>
            <div className="p-4 rounded-lg bg-gray-50 border border-gray-100">
              <span className="text-xs text-gray-500 uppercase tracking-wider font-semibold">INCONCLUSIVE Rate</span>
              <div className="text-2xl font-bold text-amber-600 mt-1">
                {calibration.verdict_sample_size ? `${(calibration.inconclusive_rate * 100).toFixed(1)}%` : '—'}
              </div>
            </div>
            <div className="p-4 rounded-lg bg-gray-50 border border-gray-100">
              <span className="text-xs text-gray-500 uppercase tracking-wider font-semibold">Avg Debate Rounds</span>
              <div className="text-2xl font-bold text-blue-600 mt-1">
                {calibration.total_debates ? calibration.avg_rounds : '—'}
              </div>
            </div>
          </div>
          <div className="text-xs text-gray-500 border-t border-gray-100 pt-4">
            {calibration.total_debates === 0
              ? 'No debates recorded yet.'
              : `${calibration.total_debates} recorded debates · ${calibration.verdict_sample_size} verdicts · ${calibration.max_round_terminations} round-cap terminations · ${calibration.counterexample_rejections} inconclusive or skipped-counterexample rounds`}
          </div>
        </div>
      )}
    </div>
  );
}
