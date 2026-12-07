import { hasOutcome } from './graphModel';

class GraphReset extends Error {}

export async function readGraphEvents(response, receive) {
  if (!response.body) throw new Error('The event stream returned no body.');
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      pending += value;
      let boundary = /\r?\n\r?\n/.exec(pending);
      while (boundary) {
        const message = pending.slice(0, boundary.index);
        pending = pending.slice(boundary.index + boundary[0].length);
        const lines = message.split(/\r?\n/);
        const event = lines.find((line) => line.startsWith('event:'))?.slice(6).trim();
        const id = lines.find((line) => line.startsWith('id:'))?.slice(3).trim();
        const data = lines.filter((line) => line.startsWith('data:'))
          .map((line) => line.slice(5).replace(/^ /, '')).join('\n');
        if (data) {
          const payload = JSON.parse(data);
          if (event === 'reset') throw new GraphReset('Refresh the workflow snapshot.');
          if (event === 'error') throw new Error('The server ended the graph stream.');
          const seq = Number(payload.seq ?? id);
          if (typeof payload.node_id === 'string' && Number.isSafeInteger(seq) && seq > 0) {
            receive({ ...payload, seq });
          }
        }
        boundary = /\r?\n\r?\n/.exec(pending);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

const SECRET_FIELD = /(^|_)(prompt|instructions?|reasoning|thought|authorization|password|token|secret)(_|$)|api.?key|credential|thinking/i;
const OPERATOR_FIELD = /worker|hostname|retrieval_distance|example_ids?/i;

function stripToolTraces(value) {
  let result = '';
  let retainedFrom = 0;
  for (const match of value.matchAll(/\{\s*"(?:name|arguments)"\s*:/g)) {
    if (match.index < retainedFrom) continue;
    let depth = 0;
    let quoted = false;
    let escaped = false;
    for (let index = match.index; index < value.length; index++) {
      const character = value[index];
      if (quoted) {
        if (escaped) escaped = false;
        else if (character === '\\') escaped = true;
        else if (character === '"') quoted = false;
      } else if (character === '"') {
        quoted = true;
      } else if (character === '{') {
        depth++;
      } else if (character === '}' && --depth === 0) {
        const candidate = value.slice(match.index, index + 1);
        if (/"name"\s*:/.test(candidate) && /"arguments"\s*:/.test(candidate)) {
          result += value.slice(retainedFrom, match.index) + '[tool trace removed]';
          retainedFrom = index + 1;
        }
        break;
      }
    }
  }
  return (result + value.slice(retainedFrom)).replace(/^\s*Function call:.*$/gm, '');
}

export function displayNode(event, isAdmin) {
  function clean(value) {
    if (Array.isArray(value)) return value.map(clean);
    if (value && typeof value === 'object') {
      if (typeof value.name === 'string' && Object.hasOwn(value, 'arguments')) return '[tool trace removed]';
      return Object.fromEntries(Object.entries(value)
        .filter(([key]) => !SECRET_FIELD.test(key) && (isAdmin || !OPERATOR_FIELD.test(key)))
        .map(([key, item]) => [key, clean(item)]));
    }
    if (typeof value !== 'string') return value;
    return stripToolTraces(value)
      // Strip escape sequences, bearer strings and recognizable credential formats.
      .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '')
      .replace(/\b(?:Bearer +[^\s"']+|sk-[A-Za-z0-9_-]{20,}|AIzaSy[A-Za-z0-9_-]{33})/gi, '[redacted]')
      .replace(/\b(?:api_key|apikey|secret|password|token) *=[ \t]*['"][^'"\r\n]+['"]/gi, '[redacted]')
      .replace(/(?<![\w/])[A-Za-z]:[\\/]+[^\s"']*|\/(?:[^\s"']*\/)*adv_review_sandbox[^\s"']*/g, '[sandbox path redacted]');
  }
  const { seq, node_id, label, kind, round, status, parents, started_at, finished_at, duration_ms, occurred_at, server_time, summary, detail } = event;
  const displayedDetail = ['reviewer', 'patcher'].includes(kind)
    ? Object.fromEntries(Object.entries(detail || {}).filter(([key]) => ['input', 'final_answer', 'patch_diff', 'example_ids', 'truncated'].includes(key)))
    : detail;
  return { seq, node_id, label: clean(label), kind, round, status, parents, started_at, finished_at, duration_ms, occurred_at, server_time, summary: clean(summary), detail: clean(displayedDetail) };
}

export function pause(milliseconds, signal) {
  return new Promise((resolve) => {
    function done() {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    }
    const timer = setTimeout(done, milliseconds);
    if (signal.aborted) done();
    else signal.addEventListener('abort', done, { once: true });
  });
}

export async function watchGraph({ url, apiKey, signal, onSnapshot, onNode, onPhase, fetcher = fetch, backoff = pause }) {
  let cursor = 0;
  let attempts = 0;
  let needsSnapshot = true;
  let ended = false;
  while (!signal.aborted) {
    try {
      if (needsSnapshot) {
        const response = await fetcher(`${url}/graph`, { headers: { 'X-API-Key': apiKey }, signal });
        if ([404, 405, 501].includes(response.status)) return onPhase('legacy');
        if ([401, 403].includes(response.status)) return onPhase('unauthorized');
        if (!response.ok) throw new Error(`Graph returned HTTP ${response.status}`);
        const snapshot = await response.json();
        if (signal.aborted) return;
        const records = Array.isArray(snapshot.nodes) ? snapshot.nodes : Object.values(snapshot.nodes || {});
        cursor = Math.max(Number(snapshot.last_seq) || 0, ...records.map((node) => Number(node.seq) || 0));
        ended = hasOutcome(Object.fromEntries(records.map((node) => [node.node_id, node])));
        onSnapshot({ ...snapshot, nodes: records });
        needsSnapshot = false;
        if (snapshot.reconstructed) return onPhase('legacy');
        if (ended) return onPhase('complete');
      }
      const response = await fetcher(`${url}/events?after_seq=${cursor}`, {
        headers: { 'X-API-Key': apiKey, 'Last-Event-ID': String(cursor) },
        signal,
      });
      if ([401, 403].includes(response.status)) return onPhase('unauthorized');
      if ([404, 405, 501].includes(response.status)) return onPhase('legacy');
      if ([409, 410].includes(response.status)) needsSnapshot = true;
      if (!response.ok) throw new Error(`Events returned HTTP ${response.status}`);
      onPhase('live');
      await readGraphEvents(response, (event) => {
        if (signal.aborted) return;
        if (event.seq > cursor) attempts = 0;
        cursor = Math.max(cursor, event.seq);
        onNode(event);
        if (event.kind === 'outcome' && !['pending', 'running'].includes(event.status)) ended = true;
      });
      if (signal.aborted) return;
      if (ended) return onPhase('complete');
    } catch (error) {
      if (signal.aborted) return;
      if (ended) return onPhase('complete');
      if (error instanceof GraphReset) needsSnapshot = true;
    }
    onPhase('reconnecting');
    attempts += 1;
    const milliseconds = Math.min(12000, 500 * (2 ** Math.min(attempts - 1, 5)));
    await backoff(milliseconds * (0.9 + Math.random() * 0.2), signal);
  }
}
