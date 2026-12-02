import { memo, useState } from 'react';
import {
  ArrowUpRight, Braces, Check, Circle, AlertCircle, Clock3, Copy, FileCode2,
  Fingerprint, GitBranch, GitMerge, Layers3, MoreHorizontal, Play, Send,
  ShieldCheck, SkipForward, Workflow, X,
} from 'lucide-react';
import { BaseEdge, EdgeLabelRenderer, Handle, Position, getSmoothStepPath } from '@xyflow/react';
import { formatDuration, formatNodeValue, humanize } from './graphModel';

const kinds = {
  trigger: [Play, 'entry'],
  context: [Layers3, 'context'],
  reviewer: [Fingerprint, 'review'],
  counterexample: [Braces, 'evidence'],
  decision: [GitBranch, 'decision'],
  patcher: [FileCode2, 'patch'],
  gate: [ShieldCheck, 'gate'],
  gate_check: [ShieldCheck, 'gate'],
  publish: [Send, 'context'],
  merge: [GitMerge, 'review'],
  outcome: [Workflow, 'entry'],
};
const statuses = {
  pending: [Circle, 'Pending'],
  running: [Clock3, 'Running'],
  succeeded: [Check, 'Succeeded'],
  failed: [X, 'Failed'],
  skipped: [SkipForward, 'Skipped'],
  cancelled: [X, 'Cancelled'],
  timed_out: [Clock3, 'Timed out'],
  stalled: [AlertCircle, 'Stalled'],
};

export function StatusChip({ status }) {
  const [Icon, label] = statuses[status] ?? statuses.pending;
  return <span className={`wf-chip wf-status-${status}`}><Icon size={12} aria-hidden="true" />{label}</span>;
}

export function NodeIcon({ kind }) {
  const [Icon, theme] = kinds[kind] ?? [Workflow, 'context'];
  return <span className={`wf-node-icon wf-icon-${theme}`}><Icon size={16} aria-hidden="true" /></span>;
}

export function KeyValues({ values }) {
  if (!Object.keys(values || {}).length) return null;
  return (
    <dl className="wf-values">
      {Object.entries(values).map(([name, value]) => (
        <div key={name}>
          <dt>{humanize(name)}</dt>
          <dd title={formatNodeValue(value)}>{formatNodeValue(value)}</dd>
        </div>
      ))}
    </dl>
  );
}

export function NodePreview({ event, side }) {
  const content = event.detail?.[side] ?? event.summary?.[side];
  return content == null || content === ''
    ? <p className="wf-empty">No {side} recorded.</p>
    : <pre className="wf-pre">{formatNodeValue(content)}</pre>;
}

export const WorkflowNode = memo(function WorkflowNode({ data, selected }) {
  const { event, status, duration, branches, openInspector, copy, copied, expanded, setExpanded } = data;
  const [side, setSide] = useState('input');
  const [menu, setMenu] = useState(false);
  const label = event.label || humanize(event.kind) || 'Workflow step';

  return (
    <article className={`wf-node-card wf-node-${status} ${selected ? 'wf-node-selected' : ''} ${data.dimmed ? 'wf-node-dimmed' : ''}`}>
      {event.kind !== 'trigger' && <Handle type="target" position={Position.Left} isConnectable={false} />}
      {event.kind !== 'outcome' && event.kind !== 'decision' && event.kind !== 'gate'
        && <Handle type="source" position={Position.Right} isConnectable={false} />}
      {event.kind === 'gate' && (
        <>
          <Handle id="main" type="source" position={Position.Right} isConnectable={false} />
          <Handle id="checks" type="source" position={Position.Bottom} isConnectable={false} />
        </>
      )}
      {event.kind === 'decision' && (
        <>
          <Handle id="pass" type="source" position={Position.Right} className="wf-port-pass" style={{ top: 61 }} isConnectable={false} />
          <Handle id="issue_found" type="source" position={Position.Right} className="wf-port-issue_found" style={{ top: 82 }} isConnectable={false} />
          <Handle id="inconclusive" type="source" position={Position.Right} className="wf-port-inconclusive" style={{ top: 103 }} isConnectable={false} />
        </>
      )}
      <header className="wf-node-head">
        <NodeIcon kind={event.kind} />
        <button type="button" className="wf-node-title nodrag" aria-expanded={expanded}
          onClick={() => setExpanded(expanded ? null : event.node_id)}>
          {label}
        </button>
        <div className="wf-node-menu-wrap">
          <button type="button" className="wf-icon-button nodrag" title={`Actions for ${label}`} aria-expanded={menu}
            onClick={() => setMenu(!menu)}><MoreHorizontal size={16} /></button>
          {menu && (
            <div className="wf-node-menu nopan nodrag">
              <button onClick={() => { openInspector(event.node_id); setMenu(false); }}>Open inspector</button>
              <button onClick={() => { copy(event.node_id); setMenu(false); }}>Copy node ID</button>
              <button onClick={() => { copy(JSON.stringify(event, null, 2)); setMenu(false); }}>Copy JSON</button>
            </div>
          )}
        </div>
      </header>
      <div className="wf-node-info">
        <div className="wf-node-state">
          <StatusChip status={status} />
          {duration != null && <span aria-label="Duration"><Clock3 size={12} /> {formatDuration(duration)}</span>}
        </div>
        {data.pendingParent && <p className="wf-empty">Waiting for parent event</p>}
        <KeyValues values={Object.fromEntries(Object.entries(event.summary || {}).slice(0, 4))} />
        {event.kind === 'decision' && (
          <div className="wf-branch-counts" aria-label="Branch counts">
            {[['pass', 'Pass'], ['issue_found', 'Issues'], ['inconclusive', 'Inconclusive']].map(([key, name]) => (
              <span key={key} className={`wf-branch-${key}`}><i aria-hidden="true" />{name} {branches[key] || 0}</span>
            ))}
          </div>
        )}
        {expanded && (
          <div className="wf-node-preview nodrag nowheel">
            <div className="wf-segment" aria-label="Node preview">
              {['input', 'output'].map((value) => <button key={value} aria-pressed={side === value} onClick={() => setSide(value)}>{humanize(value)}</button>)}
            </div>
            <NodePreview event={event} side={side} />
            <button className="wf-text-action" onClick={() => openInspector(event.node_id)}>Open inspector <ArrowUpRight size={13} /></button>
          </div>
        )}
      </div>
      <footer className="wf-node-footer">
        <span title={event.node_id}>Node ID · {event.node_id}</span>
        <button type="button" title={`Copy ${event.node_id}`} className="wf-icon-button nodrag" onClick={() => copy(event.node_id)}>
          {copied === event.node_id ? <Check size={13} /> : <Copy size={13} />}
        </button>
      </footer>
    </article>
  );
});

export function RoundGroup({ data }) {
  return <div className="wf-round-group"><span>{data.label}</span></div>;
}

export function WorkflowEdge({ id, sourceX, sourceY, sourcePosition, targetX, targetY, targetPosition, markerEnd, data }) {
  const [path, x, y] = getSmoothStepPath({ sourceX, sourceY, sourcePosition, targetX, targetY, targetPosition, borderRadius: 18, offset: 24 });
  return (
    <>
      <BaseEdge id={id} path={path} markerEnd={markerEnd} style={{ stroke: data.color, strokeWidth: 2 }}
        className={data.running ? 'wf-edge-running' : ''} />
      {data.branch && (
        <EdgeLabelRenderer>
          <span className={`wf-edge-label wf-branch-${data.branch}`} style={{ transform: `translate(-50%, -50%) translate(${x}px,${y}px)` }}>
            {humanize(data.branch)}
          </span>
        </EdgeLabelRenderer>
      )}
    </>
  );
}
