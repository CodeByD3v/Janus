const ROUND_STEPS = ['patcher', 'gate', 'context', 'reviewer', 'counterexample', 'decision'];
export const ROUND_WIDTH = 1632;
export const ROUND_ORIGIN = 288;
export const NODE_WIDTH = 222;
const SPINE = 238;
const FINAL_STEPS = ['final.gate', 'publish', 'merge', 'outcome'];

export function graphReducer(state, event) {
  if (state[event.node_id]?.seq >= event.seq) return state;
  return { ...state, [event.node_id]: event };
}

export function collectGraph(events) {
  return events.reduce(graphReducer, {});
}

export function nodePosition(node, terminalRound = 0) {
  if (node.node_id === 'trigger') return { x: 0, y: SPINE + 25 };
  const gateOffset = { linter: 0, type_check: 1, tests: 2, security_scan: 3 };
  const checkOffset = (check) => gateOffset[check] ?? (check.startsWith('check_') ? Number(check.slice(6)) - 1 : NaN);
  const gatePosition = (start, index) => ({ x: start + (index % 4) * 228, y: 486 + Math.floor(index / 4) * 210 });
  const finalStart = terminalRound ? (terminalRound + 1) * ROUND_WIDTH - 256 : ROUND_ORIGIN + 4 * 272;
  if (node.node_id.startsWith('final.gate.')) {
    const index = checkOffset(node.node_id.slice('final.gate.'.length));
    if (Number.isInteger(index) && index >= 0) return gatePosition(finalStart, index);
  }
  const match = /^r(\d+)\.([^.]+)(?:\.([^.]+))?$/.exec(node.node_id);
  if (match) {
    const [, value, step, check] = match;
    const round = Number(value);
    const start = round === 0 ? ROUND_ORIGIN : round * ROUND_WIDTH - 256;
    const slot = ROUND_STEPS.indexOf(step);
    if (step === 'gate' && check) {
      const index = checkOffset(check);
      if (Number.isInteger(index) && index >= 0) return gatePosition(start + 272, index);
    }
    if (slot >= 0 && !check) {
      return { x: start + (round === 0 ? Math.max(0, slot - 2) : slot) * 272, y: SPINE + slot % 2 * 32 };
    }
  }
  const final = FINAL_STEPS.indexOf(node.node_id);
  if (final >= 0) {
    return { x: finalStart + final * 272, y: SPINE + final % 2 * 32 };
  }

  // Put extension nodes on a separate lane using their identity, so a late
  // parent or updated status cannot move an already visible node.
  const hash = [...node.node_id].reduce((value, letter) => (value * 31 + letter.charCodeAt(0)) >>> 0, 0);
  return {
    x: (match ? Number(match[1]) * ROUND_WIDTH : 0) + hash % 12 * 244,
    y: 820 + (Math.floor(hash / 12) % 10) * 242,
  };
}

export function getGraphEdges(nodes) {
  return Object.values(nodes).flatMap((node) => (node.parents || []).map((parent, index) => ({
    id: `${parent.node_id}>${node.node_id}:${index}`,
    source: parent.node_id,
    target: node.node_id,
    branch: parent.branch,
    targetStatus: node.status,
    pending: !nodes[parent.node_id],
  })));
}

export function latestNode(nodes) {
  return Object.values(nodes).filter((node) => node.status === 'running')
    .sort((a, b) => b.seq - a.seq)[0]
    || Object.values(nodes).sort((a, b) => b.seq - a.seq)[0];
}

export function hasOutcome(nodes) {
  const outcome = Object.values(nodes).find((node) => node.kind === 'outcome');
  return Boolean(outcome && !['pending', 'running'].includes(outcome.status));
}

export function terminalDebate(status) {
  return ['completed', 'merged', 'rejected', 'error', 'swept', 'cancelled', 'timed_out'].includes(status);
}

export function humanize(key) {
  const label = String(key ?? '').replaceAll('_', ' ').replaceAll('-', ' ');
  return label ? label[0].toUpperCase() + label.slice(1) : '';
}

export function formatDuration(milliseconds) {
  if (milliseconds >= 60000) {
    const seconds = Math.floor(milliseconds / 1000);
    return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  }
  if (milliseconds >= 1000) return `${(milliseconds / 1000).toFixed(1)}s`;
  return `${Math.round(milliseconds)}ms`;
}

export function formatNodeValue(value) {
  if (value == null || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export function summarizeGate(gate) {
  const checks = Array.isArray(gate?.checks) ? gate.checks : [];
  return checks.map(({ check, passed }) => ({ check, passed: Boolean(passed) }));
}

export function reconstructDebate(debate) {
  if (!debate) return {};
  const events = [];
  function add(id, kind, label, round, parents, status, summary = {}, detail = {}) {
    events.push({ node_id: id, kind, label, round, parents, status, summary, detail, seq: events.length + 1 });
  }
  const parent = (node_id, branch) => [{ node_id, branch }];
  add('trigger', 'trigger', 'Entry point', null, [], 'succeeded', {
    source: debate.pr_number ? `PR #${debate.pr_number}` : 'API', repository: debate.pr_repo || debate.repo_ref,
  });
  let previous = 'trigger';
  let verdict;
  for (const round of [...(debate.rounds || [])].sort((a, b) => a.round_num - b.round_num)) {
    const number = round.round_num;
    const id = `r${number}`;
    const checks = summarizeGate(round.gate_result);
    if (number > 0 && (round.patch_text || round.patch_diff != null || round.code_extraction_failed)) {
      add(`${id}.patcher`, 'patcher', 'Patcher', number, parent(previous, verdict), round.code_extraction_failed ? 'failed' : 'succeeded',
        { file: debate.target_file, extraction: round.code_extraction_failed ? 'Failed' : 'Recorded' },
        { patch_diff: round.patch_diff });
      previous = `${id}.patcher`;
    }
    if (checks.length) {
      add(`${id}.gate`, 'gate', 'Validation gate', number, parent(previous), round.gate_result.passed ? 'succeeded' : 'failed',
        { checks: `${checks.filter((check) => check.passed).length} / ${checks.length} passed` }, { checks });
      for (const check of checks) {
        add(`${id}.gate.${check.check}`, 'gate_check', humanize(check.check), number, parent(`${id}.gate`),
          check.passed ? 'succeeded' : 'failed', { result: check.passed ? 'Passed' : 'Failed' });
      }
      previous = `${id}.gate`;
    }
    const callers = round.repo_context_signals?.callers;
    const examples = round.retrieved_example_ids?.length;
    if (examples || callers?.length) {
      add(`${id}.context`, 'context', 'Review context', number, parent(previous), 'succeeded', {
        examples: examples ?? 0, callers: callers?.length ?? 0,
      });
      previous = `${id}.context`;
    }
    verdict = round.reviewer_verdict?.toLowerCase();
    if (round.reviewer_text || (verdict && round.stop_reason !== 'reviewer_error')) {
      add(`${id}.reviewer`, 'reviewer', 'Reviewer', number, parent(previous), 'succeeded',
        { verdict: humanize(verdict) }, { output: round.reviewer_text });
      previous = `${id}.reviewer`;
    }
    if (round.reviewer_skipped_counterexample) {
      add(`${id}.counterexample`, 'counterexample', 'Executable evidence', number, parent(previous), 'skipped',
        { evidence: 'Counterexample skipped' });
      previous = `${id}.counterexample`;
    }
    if (verdict && round.stop_reason !== 'reviewer_error') {
      add(`${id}.decision`, 'decision', 'Conditional', number, parent(previous), 'succeeded', { verdict: humanize(verdict) });
      previous = `${id}.decision`;
    }
  }
  const checks = summarizeGate(debate.final_gate);
  if (checks.length) {
    add('final.gate', 'gate', 'Final gate', null, parent(previous, verdict), debate.final_gate.passed ? 'succeeded' : 'failed',
      { checks: `${checks.filter((check) => check.passed).length} / ${checks.length} passed` }, { checks });
    previous = 'final.gate';
  }
  if (terminalDebate(debate.status)) {
    const stoppedAtCap = debate.rounds?.some((round) => ['max_rounds', 'max_rounds_reached'].includes(round.stop_reason));
    const outcome = debate.status === 'completed'
      ? debate.merged ? 'Merge approved' : stoppedAtCap ? 'Round cap reached' : 'Rejected'
      : humanize(debate.status);
    add('outcome', 'outcome', 'Outcome', null, parent(previous, verdict), debate.merged ? 'succeeded' : 'failed', { result: outcome });
  }
  return collectGraph(events);
}
