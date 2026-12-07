import { useEffect, useRef, useState } from 'react';
import { X } from 'lucide-react';
import ActivityTimeline from '../components/ActivityTimeline';
import DiffViewer from '../components/DiffViewer';
import GateChecklist from '../components/GateChecklist';
import { displayNode } from './graphTransport';
import { KeyValues, NodeIcon, NodePreview, StatusChip } from './WorkflowNodes';
import { formatDuration, humanize } from './graphModel';

export default function WorkflowInspector({ event, status, debate, raw, onClose, url, apiKey, isAdmin }) {
  const [tab, setTab] = useState('node');
  const [side, setSide] = useState('output');
  const closeButton = useRef(null);
  const detailRequest = useRef(null);
  const [recorded, setRecorded] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { closeButton.current?.focus(); }, []);
  useEffect(() => () => detailRequest.current?.abort(), []);

  const displayed = recorded && recorded.seq === event.seq ? recorded : event;
  const { detail = {} } = displayed;
  const checks = detail.checks || detail.gate_result?.checks || [];
  const gate = checks.length ? { checks, passed: detail.gate_result?.passed ?? checks.every((check) => check.passed) } : null;
  const tabs = ['overview', 'node', 'gate', 'timeline'];

  async function loadDetail() {
    const controller = new AbortController();
    detailRequest.current = controller;
    setLoading(true);
    setError('');
    try {
      const response = await fetch(`${url}/nodes/${encodeURIComponent(event.node_id)}`, {
        headers: { 'X-API-Key': apiKey }, signal: controller.signal,
      });
      if (!response.ok) throw new Error('Recorded details are unavailable.');
      const node = displayNode(await response.json(), isAdmin);
      if (!controller.signal.aborted) setRecorded(node);
    } catch {
      if (!controller.signal.aborted) setError('Recorded details are unavailable.');
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  return (
    <aside className="wf-inspector" role="dialog" aria-label="Workflow inspector">
      <header className="wf-inspector-head">
        <div className="wf-inspector-identity">
          <NodeIcon kind={event.kind} />
          <div><h3>{event.label || humanize(event.kind)}</h3><code>{event.node_id}</code></div>
        </div>
        <button className="wf-icon-button" ref={closeButton} onClick={onClose} title="Close inspector"><X size={19} /></button>
      </header>
      <div className="wf-inspector-tabs" aria-label="Inspector sections">
        {tabs.map((value) => (
          <button key={value} aria-pressed={tab === value} onClick={() => setTab(value)}>{humanize(value)}</button>
        ))}
      </div>
      <div className="wf-inspector-content">
        {tab === 'overview' && (
          <KeyValues values={{
            repository: debate.pr_repo || debate.repo_ref,
            file: debate.target_file,
            ...(debate.pr_number && { pull_request: `#${debate.pr_number}` }),
            status: humanize(debate.status),
            request: debate.ticket,
          }} />
        )}
        {tab === 'node' && (
          <>
            <StatusChip status={status} />
            {url && detail.truncated && displayed === event && (
              <button className="wf-text-action" onClick={loadDetail} disabled={loading}>
                {loading ? 'Loading details…' : 'Load recorded details'}
              </button>
            )}
            {error && <p role="alert">{error}</p>}
            {raw ? <pre className="wf-pre wf-raw">{JSON.stringify(displayed, null, 2)}</pre> : (
              <>
                <KeyValues values={event.summary} />
                <div className="wf-segment" aria-label="Inspector input or output">
                  {['input', 'output'].map((value) => <button key={value} aria-pressed={side === value} onClick={() => setSide(value)}>{humanize(value)}</button>)}
                </div>
                {(side !== 'output' || event.kind !== 'patcher' || detail.final_answer) && (
                  <NodePreview event={displayed} side={side} />
                )}
                {event.kind === 'counterexample' && side === 'output' && (
                  <>
                    {typeof detail.confirmed === 'boolean' && event.status !== 'skipped' && (
                      <p className={`wf-evidence wf-evidence-${detail.confirmed ? 'pass' : 'issue_found'}`}>
                        {detail.confirmed ? 'Executable evidence confirmed' : 'Evidence rejected · INCONCLUSIVE'}
                      </p>
                    )}
                    {detail.test_source && <pre className="wf-pre">{detail.test_source}</pre>}
                  </>
                )}
                {event.kind === 'patcher' && side === 'output' && (typeof detail.patch_diff === 'string'
                  ? <DiffViewer patchDiff={detail.patch_diff} filename={debate.target_file} />
                  : <p className="wf-empty">No diff available.</p>)}
              </>
            )}
          </>
        )}
        {tab === 'gate' && (
          <>
            {gate ? (
              <>
                <GateChecklist title="Validation results" gateResult={gate} />
                {checks.some((check) => check.duration_ms != null || check.detail) && (
                  <ul className="wf-check-details">
                    {checks.map((check) => (
                      <li key={check.check}>
                        <strong>{humanize(check.check)}</strong>
                        {check.duration_ms != null && <span>{formatDuration(check.duration_ms)}</span>}
                        {check.detail && <pre className="wf-pre">{check.detail}</pre>}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : event.kind === 'gate_check' ? (
              <>
                <StatusChip status={status} />
                <KeyValues values={{ ...event.summary, ...(event.duration_ms != null && { duration: formatDuration(event.duration_ms) }) }} />
                <NodePreview event={event} side="output" />
              </>
            ) : <p className="wf-empty">No gate results for this node.</p>}
            {(detail.baseline_failures_suppressed || detail.gate_result?.baseline_failures_suppressed) && (
              <p className="wf-empty">Pre-existing baseline failures were suppressed.</p>
            )}
          </>
        )}
        {tab === 'timeline' && <ActivityTimeline debate={debate} />}
        {detail.truncated && <p className="wf-empty">This payload was truncated by the server.</p>}
      </div>
    </aside>
  );
}
