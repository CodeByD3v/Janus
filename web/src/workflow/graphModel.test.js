import { describe, expect, it } from 'vitest';
import sample from '../fixtures/two_round_debate.json';
import { collectGraph, getGraphEdges, graphReducer, nodePosition, reconstructDebate } from './graphModel';

describe('workflow event state', () => {
  it('applies each version once and converges when events arrive out of order', () => {
    const [started, finished] = sample;
    const state = collectGraph([started, finished]);
    expect(graphReducer(state, finished)).toBe(state);
    expect(graphReducer(state, started)).toBe(state);
    expect(collectGraph([...sample].reverse())).toEqual(collectGraph(sample));
  });

  it('resolves an edge once its parent arrives', () => {
    const child = sample.find((node) => node.node_id === 'r0.context');
    const partial = collectGraph([child]);
    expect(getGraphEdges(partial)).toEqual([expect.objectContaining({
      source: 'trigger', target: 'r0.context', pending: true,
    })]);
    expect(getGraphEdges(graphReducer(partial, sample[0]))[0].pending).toBe(false);
  });

  it('keeps existing positions as later rounds or node versions arrive', () => {
    const prefix = sample.filter((event) => event.round < 2 && event.round != null || event.node_id === 'trigger');
    const before = collectGraph(prefix);
    const after = collectGraph(sample);
    for (const id of Object.keys(before)) {
      expect(nodePosition(after[id])).toEqual(nodePosition(before[id]));
    }
    const extension = { node_id: 'r1.second_review', kind: 'custom_review', seq: 31 };
    expect(nodePosition({ ...extension, seq: 57 })).toEqual(nodePosition(extension));
    expect(nodePosition(after['final.gate'], 2).x).toBeGreaterThan(nodePosition(after['r2.decision']).x);
  });

  it('reconstructs only steps supported by stored round data and keeps diff inputs', () => {
    const graph = reconstructDebate({
      status: 'completed', merged: false, repo_ref: 'fixture/repo', target_file: 'example.py',
      rounds: [{
        round_num: 1, reviewer_verdict: 'INCONCLUSIVE', reviewer_text: 'Needs more evidence',
        retrieved_example_ids: ['hidden-example'], reviewer_skipped_counterexample: true,
        patch_diff: '--- before\n+++ after\n@@ -1 +1 @@\n-original\n+updated\n',
        gate_result: { passed: false, checks: [{ check: 'tests', passed: false, detail: 'private-output' }] },
      }],
    });
    expect(graph['r1.patcher'].detail.patch_diff).toContain('+updated');
    expect(graph['r1.counterexample'].status).toBe('skipped');
    expect(graph.outcome.summary.result).toBe('Rejected');
    expect(JSON.stringify(graph)).not.toMatch(/hidden-example|private-output/);
    expect(Object.values(graph).every((event) => event.started_at === undefined)).toBe(true);
  });
});
