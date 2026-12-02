import { useEffect, useRef, useState } from 'react';
import { X } from 'lucide-react';
import ActivityTimeline from '../components/ActivityTimeline';
import DiffViewer from '../components/DiffViewer';
import GateChecklist from '../components/GateChecklist';
import { KeyValues, NodeIcon, NodePreview, StatusChip } from './WorkflowNodes';
import { formatDuration, humanize } from './graphModel';

export default function WorkflowInspector({ event, status, debate, raw, onClose }) {
  const [tab, setTab] = useState('node');
  const [side, setSide] = useState('output');
  const closeButton = useRef(null);
  useEffect(() => { closeButton.current?.focus(); }, []);

  const { detail = {} } = event;
  const checks = detail.checks || detail.gate_result?.checks || [];
  const gate = checks.length ? { checks, passed: detail.gate_result?.passed ?? checks.every((check) => check.passed) } : null;
  const tabs = ['overview', 'node', 'gate', 'timeline'];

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
            {raw ? <pre className="wf-pre wf-raw">{JSON.stringify(event, null, 2)}</pre> : (
              <>
                <KeyValues values={event.summary} />
                <div className="wf-segment" aria-label="Inspector input or output">
                  {['input', 'output'].map((value) => <button key={value} aria-pressed={side === value} onClick={() => setSide(value)}>{humanize(value)}</button>)}
                </div>
                {(side !== 'output' || event.kind !== 'patcher' || detail.output) && (
                  <NodePreview event={event} side={side} />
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
