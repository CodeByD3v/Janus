import { expect, it, vi } from 'vitest';
import { displayNode, readGraphEvents, watchGraph } from './graphTransport';

function stream(...chunks) {
  return new Response(new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(new TextEncoder().encode(chunk));
      controller.close();
    },
  }));
}

it('parses split CRLF frames, comments and multiline SSE data', async () => {
  const events = [];
  await readGraphEvents(stream(
    ': keep-alive\r\n\r\nid: 12\r\nevent: node\r\ndata: {"node_id":"r0.review",\r',
    '\ndata: "kind":"reviewer"}\r\n\r\n',
  ), (event) => events.push(event));
  expect(events).toEqual([{ node_id: 'r0.review', kind: 'reviewer', seq: 12 }]);
});

it('reconnects from the highest applied sequence and preserves the auth header', async () => {
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json({ nodes: [{ node_id: 'trigger', seq: 1 }], last_seq: 1 }))
    .mockResolvedValueOnce(stream('id: 3\ndata: {"node_id":"r0.reviewer","status":"running"}\n\n'))
    .mockResolvedValueOnce(stream('id: 6\ndata: {"node_id":"outcome","kind":"outcome","status":"succeeded"}\n\n'));
  const backoff = vi.fn();
  const onPhase = vi.fn();
  const onNode = vi.fn();
  await watchGraph({
    url: '/admin/debates/sample', apiKey: 'fixture-key', signal: new AbortController().signal,
    fetcher, backoff, onSnapshot: vi.fn(), onNode, onPhase,
  });
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    '/admin/debates/sample/graph', '/admin/debates/sample/events?after_seq=1', '/admin/debates/sample/events?after_seq=3',
  ]);
  expect(fetcher.mock.calls[2][1].headers).toEqual({ 'X-API-Key': 'fixture-key', 'Last-Event-ID': '3' });
  expect(onNode.mock.calls.map(([node]) => node.seq)).toEqual([3, 6]);
  expect(onPhase.mock.calls.flat()).toEqual(['live', 'reconnecting', 'live', 'complete']);
});

it('does not treat an authorization failure as an unavailable endpoint', async () => {
  const phase = vi.fn();
  await watchGraph({
    url: '/debates/fixture', apiKey: 'fixture-key', signal: new AbortController().signal,
    fetcher: async () => new Response('', { status: 403 }), onSnapshot: vi.fn(), onNode: vi.fn(), onPhase: phase,
  });
  expect(phase).toHaveBeenCalledExactlyOnceWith('unauthorized');
});

it('defensively removes prompts and tenant-ineligible fields before storing a node in display state', () => {
  const event = { seq: 1, node_id: 'test', detail: {
    system_prompt: 'hidden', worker_id: 'private-worker', example_ids: ['one'],
    trace: 'Tool result: {"name": "fixture", "arguments": {"nested": {"x": 1}}}',
    output: '\x1b[33mRead /tmp/adv_review_sandbox_fixture/x.py with Bearer fixture-key\x1b[0m',
  } };
  const tenant = displayNode(event, false);
  expect(tenant.detail).toEqual({ trace: 'Tool result: [tool trace removed]', output: 'Read [sandbox path redacted] with [redacted]' });
  expect(displayNode(event, true).detail).toMatchObject({ worker_id: 'private-worker', example_ids: ['one'] });
  expect(displayNode(event, true).detail.system_prompt).toBeUndefined();
});
