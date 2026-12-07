import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Background, BackgroundVariant, MarkerType, MiniMap, ReactFlow,
  ReactFlowProvider, useReactFlow,
} from '@xyflow/react';
import {
  Braces, ChevronLeft, HelpCircle, Crosshair, Maximize, Minus, Pause, Play,
  Plus, Radio, RotateCcw, Search, Workflow, X,
} from 'lucide-react';
import '@xyflow/react/dist/style.css';
import './workflow.css';
import exampleEvents from '../fixtures/two_round_debate.json';
import {
  collectGraph, getGraphEdges, graphReducer, hasOutcome, humanize, latestNode, nodePosition,
  NODE_WIDTH, reconstructDebate, ROUND_ORIGIN, ROUND_WIDTH, terminalDebate,
} from './graphModel';
import { displayNode, readGraphEvents, watchGraph } from './graphTransport';
import { RoundGroup, StatusChip, WorkflowEdge, WorkflowNode } from './WorkflowNodes';
import WorkflowInspector from './WorkflowInspector';

const nodeTypes = { workflow: WorkflowNode, round: RoundGroup };
const edgeTypes = { workflow: WorkflowEdge };
const SAMPLE = {
  id: 'demo-workflow', pr_repo: 'janus-fixtures/names', pr_number: 87,
  ticket: 'Handle missing names in normalize_name', target_file: 'src/names.py',
  status: 'completed', merged: true, rounds: [
    { round_num: 0, created_at: exampleEvents.find((e) => e.node_id === 'r0.decision' && e.finished_at).finished_at },
    { round_num: 1, created_at: exampleEvents.find((e) => e.node_id === 'r1.decision' && e.finished_at).finished_at },
    { round_num: 2, created_at: exampleEvents.find((e) => e.node_id === 'r2.decision' && e.finished_at).finished_at },
  ],
  created_at: exampleEvents[0].server_time,
  updated_at: exampleEvents.at(-1).server_time,
};
const SAMPLE_GRAPH = collectGraph(exampleEvents);
const BRANCH_COLORS = { pass: '#248258', issue_found: '#b45159', inconclusive: '#7d8292' };
const DEFAULT_STALL = 270000;

function timestamp(event) {
  return Date.parse(event.occurred_at || event.server_time || event.finished_at || event.started_at) || 0;
}

function useWorkflowFeed({ url, apiKey, isAdmin, demo, enabled }) {
  const [feed, setFeed] = useState({ nodes: {}, key: null, phase: 'loading', clock: 0 });
  useEffect(() => {
    if (demo || !enabled) return;
    const controller = new AbortController();
    setFeed({ nodes: {}, key: apiKey, phase: 'loading', clock: 0 });
    const options = {
      url, apiKey, signal: controller.signal,
      onSnapshot(snapshot) {
        const nodes = collectGraph(snapshot.nodes.map((event) => displayNode(event, isAdmin)));
        setFeed((current) => ({
          ...current, nodes, reconstructed: snapshot.reconstructed,
          clock: snapshot.server_time ? Date.parse(snapshot.server_time) - Date.now() : 0,
          stall: snapshot.stalled_after_ms, maxRounds: snapshot.max_rounds,
        }));
      },
      onNode(raw) {
        const node = displayNode(raw, isAdmin);
        setFeed((current) => ({
          ...current, nodes: graphReducer(current.nodes, node),
          clock: node.server_time ? Date.parse(node.server_time) - Date.now() : current.clock,
        }));
      },
      onPhase(phase) {
        setFeed((current) => ({ ...current, phase, ...(phase === 'unauthorized' && { nodes: {} }) }));
      },
    };
    watchGraph(options);
    return () => controller.abort();
  }, [url, apiKey, isAdmin, demo, enabled]);

  return demo ? { nodes: SAMPLE_GRAPH, phase: 'complete', clock: 0, maxRounds: 5 }
    : feed.key === apiKey ? feed : { nodes: {}, phase: 'loading', clock: 0 };
}

function useReplay({ demo, enabled, fallbackHistory, url, apiKey, isAdmin }) {
  const [history, setHistory] = useState(null);
  const [cursor, setCursor] = useState(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState('1');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const request = useRef(null);
  const events = demo ? exampleEvents : history ?? fallbackHistory;
  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    request.current?.abort();
    setHistory(null);
    setCursor(null);
    setPlaying(false);
    setLoading(false);
    setError('');
  }, [url, apiKey]);

  async function start() {
    setError('');
    let available = events;
    if (!demo && !history && enabled) {
      request.current?.abort();
      const controller = new AbortController();
      request.current = controller;
      setLoading(true);
      try {
        const response = await fetch(`${url}/events?after_seq=0`, { signal: controller.signal, headers: { 'X-API-Key': apiKey } });
        if (!response.ok) throw new Error('Replay history is unavailable.');
        const records = new Map();
        await readGraphEvents(response, (event) => records.set(event.seq, displayNode(event, isAdmin)));
        if (controller.signal.aborted) return;
        available = [...records.values()].sort((a, b) => a.seq - b.seq);
        if (!available.length) throw new Error('No recorded events to replay.');
        setHistory(available);
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
        return;
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    if (!available.length) return;
    setCursor(speed === 'instant' ? available.length : 1);
    setPlaying(speed !== 'instant' && available.length > 1);
  }

  useEffect(() => {
    if (!playing || cursor == null || cursor >= events.length) return;
    const elapsed = timestamp(events[cursor]) - timestamp(events[cursor - 1]);
    const timer = setTimeout(() => {
      setCursor(cursor + 1);
      if (cursor + 1 >= events.length) setPlaying(false);
    }, speed === 'instant' ? 0 : Math.max(90, (elapsed > 0 ? elapsed : 600) / Number(speed)));
    return () => clearTimeout(timer);
  }, [cursor, events, playing, speed]);

  function seek(value) {
    setPlaying(false);
    setCursor(Number(value));
  }

  return { events, cursor, playing, setPlaying, seek, speed, setSpeed, start, error, loading,
    showFull() {
      setCursor(null);
      setPlaying(false);
    },
  };
}

function ReplayControls({ replay, recordedCount, onFollow }) {
  const { events, cursor, playing, setPlaying, seek, speed, setSpeed, start, showFull, error, loading } = replay;
  const isReplaying = cursor != null;
  const total = isReplaying ? events.length : recordedCount;
  return (
    <div className="wf-replay">
      <div className="wf-replay-controls">
        <button className="wf-replay-button" disabled={loading} onClick={() => { onFollow(); start(); }}><RotateCcw size={15} /> Replay from start</button>
        {isReplaying && (
          <button className="wf-icon-button" onClick={() => {
            if (playing) setPlaying(false);
            else if (cursor >= events.length) start();
            else { onFollow(); setPlaying(true); }
          }} title={playing ? 'Pause replay' : 'Play replay'}>
            {playing ? <Pause size={17} /> : <Play size={17} />}
          </button>
        )}
        <label className="wf-scrubber">
          <span className="sr-only">Replay position</span>
          <input type="range" min="0" max={Math.max(1, total)} value={cursor ?? total} disabled={!isReplaying} onChange={(event) => seek(event.target.value)} />
        </label>
        <span className="wf-replay-count">{cursor ?? total} / {total}</span>
        <label className="wf-speed">
          <span className="sr-only">Replay speed</span>
          <select value={speed} onChange={(event) => {
            setSpeed(event.target.value);
            if (event.target.value === 'instant' && isReplaying) seek(events.length);
          }}>
            <option value="1">1×</option><option value="2">2×</option><option value="5">5×</option><option value="instant">Instant</option>
          </select>
        </label>
        {isReplaying && <button className="wf-text-action" onClick={showFull}>Full graph</button>}
      </div>
      {loading && <p className="wf-empty" role="status">Loading replay history…</p>}
      {error && <p className="wf-empty" role="alert">{error}</p>}
    </div>
  );
}

function Canvas({ nodes, feed, debate, demo, replay, recordedCount, url, apiKey, isAdmin }) {
  const flow = useReactFlow();
  const [initialized, setInitialized] = useState(false);
  const [measurements, setMeasurements] = useState({});
  const [follow, setFollow] = useState(!demo && feed.phase !== 'legacy');
  const [expanded, setExpanded] = useState(null);
  const [selected, setSelected] = useState(null);
  const [raw, setRaw] = useState(false);
  const [query, setQuery] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const [time, setTime] = useState(Date.now);
  const lastNode = useRef(null);
  const lastFocus = useRef(null);
  const lastFollowed = useRef(null);
  const terminalRound = useRef(null);
  const relevant = Object.values(nodes);
  const active = latestNode(nodes);
  const replaying = replay.cursor != null;
  const finished = hasOutcome(nodes) || (feed.phase === 'legacy' && terminalDebate(debate.status));
  const live = !replaying && feed.phase === 'live' && !finished;
  const replayEvent = replaying ? replay.events[replay.cursor - 1] : null;
  const replayElapsed = Math.max(0, time - lastNode.current?.tickAt || 0);
  const clock = replayEvent ? timestamp(replayEvent) + (replay.playing ? replayElapsed * (Number(replay.speed) || 1) : 0) : time + feed.clock;
  const hasRunningNodes = relevant.some((node) => node.status === 'running');

  useEffect(() => {
    if (!hasRunningNodes || (replaying && !replay.playing)) return;
    const timer = setInterval(() => setTime(Date.now()), 250);
    return () => clearInterval(timer);
  }, [hasRunningNodes, replaying, replay.playing]);

  useEffect(() => {
    lastNode.current = { tickAt: Date.now() };
    setTime(Date.now());
  }, [replay.cursor]);

  const search = query.trim().toLowerCase();
  const matches = search ? relevant.filter((node) => [node.label, node.node_id, node.kind, node.status, humanize(node.kind), humanize(node.status)]
    .filter(Boolean).some((item) => String(item).toLowerCase().includes(search))) : [];
  const matchIds = new Set(matches.map((node) => node.node_id));
  const graphEdges = getGraphEdges(nodes);
  const positions = useMemo(() => {
    if (terminalRound.current == null && relevant.some((node) => ['final.gate', 'publish', 'merge', 'outcome'].includes(node.node_id))) {
      terminalRound.current = Math.max(0, ...relevant.map((node) => Number(node.round) || 0));
    }
    return Object.fromEntries(relevant.map((node) => [node.node_id, nodePosition(node, terminalRound.current ?? 0)]));
  // Node identities are stable across ticks that only update a live timer.
  }, [nodes]);

  const rememberDimensions = useCallback((changes) => {
    const resized = changes.filter((change) => change.type === 'dimensions' && change.dimensions);
    if (!resized.length) return;
    setMeasurements((previous) => {
      const next = { ...previous };
      let changed = false;
      for (const { id, dimensions } of resized) {
        if (next[id]?.width !== dimensions.width || next[id]?.height !== dimensions.height) {
          next[id] = dimensions;
          changed = true;
        }
      }
      return changed ? next : previous;
    });
  }, []);

  const focusNode = useCallback((vertex, zoom) => {
    if (!vertex || !positions[vertex.node_id]) return;
    const position = positions[vertex.node_id];
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    flow.setCenter(position.x + NODE_WIDTH / 2, position.y + 92, { zoom: zoom ?? flow.getZoom(), duration: reduced ? 0 : 240 });
  }, [flow, positions]);

  const focusId = relevant.reduce((last, node) => (!last || node.seq > last.seq ? node : last), null)?.node_id;
  useEffect(() => {
    if (!follow || (!live && !replaying)) {
      lastFollowed.current = null;
      return;
    }
    if (!initialized || !focusId || lastFollowed.current === focusId) return;
    lastFollowed.current = focusId;
    focusNode({ node_id: focusId }, Math.max(0.56, flow.getZoom()));
  }, [follow, initialized, focusId, live, replaying, focusNode, flow]);

  const openInspector = useCallback((id) => {
    lastFocus.current = document.activeElement;
    setSelected(id);
  }, []);
  const closeInspector = useCallback(() => {
    setSelected(null);
    setRaw(false);
    lastFocus.current?.focus();
  }, []);

  const copy = useCallback(async (value) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopyError(false);
    } catch {
      setCopyError(true);
    }
  }, []);

  function durationFor(node) {
    if (node?.status !== 'running' || !node.started_at) return node?.duration_ms ?? null;
    const start = Date.parse(node.started_at);
    return Number.isFinite(start) ? Math.max(0, clock - start) : null;
  }

  function statusFor(node) {
    const duration = durationFor(node);
    return node.status === 'running' && duration != null && duration >= (feed.stall || DEFAULT_STALL)
      ? 'stalled' : node.status;
  }

  const roundNumbers = [...new Set(relevant.map((node) => node.round).filter((round) => Number.isInteger(round)))].sort((a, b) => a - b);
  const groups = roundNumbers.map((round) => {
    const start = round === 0 ? ROUND_ORIGIN : round * ROUND_WIDTH - 256;
    return {
      id: `group-${round}`, type: 'round', position: { x: start - 27, y: 151 },
      width: round === 0 ? 1092 : ROUND_WIDTH - 9, height: 559,
      selectable: false, draggable: false, focusable: false, zIndex: -1,
      data: { label: round === 0 ? 'Initial review' : `Round ${round}${feed.maxRounds ? ` of ${feed.maxRounds}` : ''}` },
    };
  });
  const branches = {};
  const pendingParents = new Set(graphEdges.filter((edge) => edge.pending).map((edge) => edge.target));
  for (const edge of graphEdges) {
    if (!edge.branch) continue;
    branches[edge.source] ??= {};
    branches[edge.source][edge.branch] = (branches[edge.source][edge.branch] || 0) + 1;
  }
  const groupByRound = new Map(roundNumbers.map((round, index) => [round, groups[index]]));
  const vertices = [...relevant].sort((a, b) => (positions[a.node_id].x - positions[b.node_id].x) || (positions[a.node_id].y - positions[b.node_id].y)).map((event) => {
    const duration = durationFor(event);
    const status = statusFor(event);
    const group = groupByRound.get(event.round);
    const absolute = positions[event.node_id];
    const position = group && absolute.y < group.position.y + group.height
      ? { x: absolute.x - group.position.x, y: absolute.y - group.position.y }
      : absolute;
    return {
      id: event.node_id, type: 'workflow', position,
      ...(position !== absolute && { parentId: group.id }),
      width: NODE_WIDTH, measured: measurements[event.node_id], draggable: false, selected: selected === event.node_id, zIndex: expanded === event.node_id ? 4 : 2,
      ariaLabel: `${event.label || humanize(event.kind)}, ${event.round == null ? '' : `round ${event.round}, `}${humanize(status)}${duration == null ? '' : `, ${Math.floor(duration / 1000)} seconds`}`,
      data: {
        event, status, duration, openInspector, copy, setExpanded,
        expanded: expanded === event.node_id, branches: branches[event.node_id] || {},
        dimmed: Boolean(search && !matchIds.has(event.node_id)),
        pendingParent: pendingParents.has(event.node_id),
      },
    };
  });
  const links = graphEdges.filter((edge) => !edge.pending).map((edge) => {
    const source = nodes[edge.source];
    const target = nodes[edge.target];
    const targetStatus = statusFor(target);
    const running = targetStatus === 'running';
    const color = running ? '#5a59d6' : BRANCH_COLORS[edge.branch]
      || (targetStatus === 'failed' ? '#b45159' : ['timed_out', 'stalled'].includes(targetStatus) ? '#aa732c' : '#545c72');
    const branch = Object.hasOwn(BRANCH_COLORS, edge.branch) ? edge.branch : undefined;
    return {
      id: edge.id, source: edge.source, target: edge.target, type: 'workflow', zIndex: 1,
      sourceHandle: source.kind === 'decision' ? branch || 'inconclusive'
        : source.kind === 'gate' ? target.kind === 'gate_check' ? 'checks' : 'main' : undefined,
      data: { color, running, branch },
      markerEnd: { type: MarkerType.ArrowClosed, color, width: 15, height: 15 },
    };
  });

  function jumpTo(node) {
    setFollow(false);
    setSearchOpen(false);
    openInspector(node.node_id);
    focusNode(node, 0.9);
  }

  const selection = nodes[selected];
  const mode = feed.phase;
  return (
    <section className="wf-shell" aria-label="Debate workflow graph">
      <header className="wf-chrome">
        <div className="wf-canvas-title">
          <span className="wf-brand-icon"><Workflow size={17} /></span>
          <div><h2>Execution graph</h2><p>{relevant.length} {relevant.length === 1 ? 'node' : 'nodes'} · {links.length} {links.length === 1 ? 'connection' : 'connections'}</p></div>
        </div>
        <div className="wf-canvas-actions">
          {demo && <span className="wf-mode-pill">Sample replay</span>}
          {!demo && mode === 'legacy' && <span className="wf-mode-pill">Reconstructed from summary</span>}
          {!demo && mode === 'loading' && <span className="wf-mode-pill" role="status">Loading graph…</span>}
          {!demo && mode === 'reconnecting' && <span className="wf-mode-pill wf-mode-warn" role="status">Reconnecting…</span>}
          {!demo && mode === 'live' && <span className="wf-mode-pill wf-mode-live"><Radio size={13} /> Live events</span>}
          <div className="wf-search">
            <Search size={16} aria-hidden="true" />
            <input type="search" placeholder="Search nodes" aria-label="Search nodes" value={query}
              onFocus={() => setSearchOpen(true)} onChange={(event) => { setQuery(event.target.value); setSearchOpen(true); }}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && matches[0]) { event.preventDefault(); jumpTo(matches[0]); }
                if (event.key === 'Escape') { event.stopPropagation(); setSearchOpen(false); setQuery(''); }
              }} />
            {search && searchOpen && (
              <div className="wf-search-results">
                {matches.length ? matches.slice(0, 8).map((node) => (
                  <button key={node.node_id} onClick={() => jumpTo(node)}>
                    <span>{node.label || humanize(node.kind)}</span><code>{node.node_id}</code>
                  </button>
                )) : <p>No matching nodes.</p>}
              </div>
            )}
          </div>
        </div>
      </header>
      <div className="wf-canvas" onKeyDownCapture={(event) => {
        if (event.key === 'Escape' && selection) closeInspector();
        if (event.key === 'Enter' && !event.target.closest('button, input')) {
          const id = event.target.closest('.react-flow__node')?.dataset.id;
          if (nodes[id]) {
            event.preventDefault();
            event.stopPropagation();
            openInspector(id);
          }
        }
      }}>
        <ReactFlow
          nodes={[...groups, ...vertices]} edges={links} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
          defaultViewport={{ x: 106, y: -19, zoom: 0.91 }} minZoom={0.12} maxZoom={1.65}
          nodesDraggable={false} nodesConnectable={false} edgesFocusable={false} elementsSelectable
          panOnDrag zoomOnScroll zoomOnPinch selectionOnDrag={false} proOptions={{ hideAttribution: true }}
          onInit={() => setInitialized(true)} onNodesChange={rememberDimensions} onMoveStart={(event) => { if (event) setFollow(false); }}
          onNodeClick={(event, node) => {
            if (nodes[node.id] && !event.target.closest('button')) setExpanded(expanded === node.id ? null : node.id);
          }}
          onNodeDoubleClick={(_, node) => { if (nodes[node.id]) openInspector(node.id); }}
        >
          <Background variant={BackgroundVariant.Dots} gap={22} size={1.05} color="#c5c9db" />
          <MiniMap className="wf-minimap" style={{ width: 148, height: 80 }} maskColor="#ececf377" pannable zoomable onClick={() => setFollow(false)} ariaLabel="Workflow minimap"
            nodeColor={(node) => node.type === 'round' ? '#edf0f9' : node.data?.event?.status === 'failed' ? '#d8969f' : '#8d90ba'} />
        </ReactFlow>
        <div className="wf-toolbar" aria-label="Graph controls">
          <button className="wf-icon-button" title="Fit view" onClick={() => {
            setFollow(false);
            flow.fitView({ nodes: vertices, padding: 0.16 });
          }}><Maximize size={17} /></button>
          <button className="wf-icon-button" title="Follow live" aria-pressed={follow} onClick={() => {
            setFollow(!follow);
            if (!follow) focusNode(active, 0.85);
          }}><Crosshair size={17} /></button>
          <button className="wf-icon-button" title="Raw JSON" aria-pressed={raw} disabled={!active} onClick={() => {
            if (!selection && active) openInspector(active.node_id);
            setRaw(!raw);
          }}><Braces size={17} /></button>
        </div>
        <div className="wf-zoom" aria-label="Zoom controls">
          <button className="wf-icon-button" title="Zoom in" onClick={() => { setFollow(false); flow.zoomIn(); }}><Plus size={17} /></button>
          <button className="wf-icon-button" title="Zoom out" onClick={() => { setFollow(false); flow.zoomOut(); }}><Minus size={17} /></button>
        </div>
        {live && !follow && active && (
          <button className="wf-jump" onClick={() => { setFollow(true); focusNode(active, 0.85); }}><Radio size={15} /> Jump to live</button>
        )}
        {!relevant.length && (
          <div className="wf-canvas-empty" role={mode === 'unauthorized' ? 'alert' : 'status'}>
            <HelpCircle size={22} />
            <p>{mode === 'unauthorized' ? 'Graph access denied.' : mode === 'reconnecting' ? 'Waiting for the graph connection.' : 'Waiting for recorded workflow steps.'}</p>
          </div>
        )}
        {!demo && mode === 'legacy' && !debate.rounds?.length && debate.status === 'queued' && (
          <div className="wf-queued"><span /> Waiting for a worker</div>
        )}
        {copyError && <p className="wf-copy-error" role="alert">Clipboard unavailable.</p>}
        {selection && <WorkflowInspector key={selection.node_id} event={selection} status={statusFor(selection)} debate={debate} raw={raw} onClose={closeInspector}
          url={feed.phase === 'legacy' ? '' : url} apiKey={apiKey} isAdmin={isAdmin} />}
      </div>
      {(replaying || (finished && relevant.length > 0 && (demo || mode === 'complete' || mode === 'legacy'))) && (
        <ReplayControls replay={replay} recordedCount={recordedCount} onFollow={() => setFollow(true)} />
      )}
    </section>
  );
}

export default function WorkflowGraph({ debate = SAMPLE, url = '', apiKey = '', isAdmin = false, demo = false, onBack }) {
  const feed = useWorkflowFeed({ url, apiKey, isAdmin, demo, enabled: Boolean(url && debate) });
  const reconstructed = useMemo(() => reconstructDebate(debate), [debate]);
  const nodes = feed.phase === 'legacy' ? reconstructed : feed.nodes;
  const fallbackHistory = useMemo(() => Object.values(nodes).sort((a, b) => a.seq - b.seq), [nodes]);
  const replay = useReplay({ demo, enabled: feed.phase === 'complete', fallbackHistory, url, apiKey, isAdmin });
  const displayed = replay.cursor == null ? nodes : collectGraph(replay.events.slice(0, replay.cursor));

  return (
    <>
      {demo && (
        <div className="wf-demo-heading">
          <button className="wf-back" onClick={onBack}><ChevronLeft size={16} /> Debates</button>
          <div className="wf-demo-heading-inner">
            <div><p>{debate.pr_repo} · PR #{debate.pr_number}</p><h1>{debate.ticket}</h1></div>
            <StatusChip status={replay.playing ? 'running' : replay.cursor != null && replay.cursor < replay.events.length ? 'pending' : 'succeeded'} />
          </div>
        </div>
      )}
      <ReactFlowProvider>
        <Canvas nodes={displayed} feed={feed} debate={debate} demo={demo} replay={replay} url={url} apiKey={apiKey} isAdmin={isAdmin}
          recordedCount={demo ? exampleEvents.length : fallbackHistory.length} />
      </ReactFlowProvider>
    </>
  );
}
