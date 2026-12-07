// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import sample from '../fixtures/two_round_debate.json';
import { displayNode } from './graphTransport';
import WorkflowInspector from './WorkflowInspector';

afterEach(cleanup);

it('shows only the final answer in the Reviewer inspector and its raw view', () => {
  const event = displayNode({
    kind: 'reviewer', node_id: 'r0.reviewer', status: 'succeeded',
    detail: { final_answer: 'The case is covered.', output: 'Wait, I am still reviewing.' },
  }, true);
  const props = { event, status: event.status, debate: {}, onClose: vi.fn() };
  const { rerender } = render(<WorkflowInspector {...props} />);
  expect(screen.getByText('The case is covered.')).toBeTruthy();
  expect(screen.queryByText(/still reviewing/)).toBeNull();
  rerender(<WorkflowInspector {...props} raw />);
  expect(screen.getByText(/The case is covered/)).toBeTruthy();
  expect(screen.queryByText(/still reviewing/)).toBeNull();
});

it('renders actual changes in the patcher inspector', () => {
  const event = sample.find((node) => node.node_id === 'r2.patcher' && node.finished_at);
  render(<WorkflowInspector event={event} status={event.status} debate={{ target_file: 'src/names.py' }} onClose={vi.fn()} />);
  const table = screen.getByRole('table');
  expect(within(table).getByRole('columnheader', { name: 'Before' })).toBeTruthy();
  expect(within(table).getByRole('columnheader', { name: 'After' })).toBeTruthy();
  expect(table.textContent).toContain('return None');
  expect(table.textContent).toContain('return ""');
});

it('shows the recorded check status and duration in the gate tab', () => {
  const event = sample.find((node) => node.node_id === 'r1.gate' && node.finished_at);
  render(<WorkflowInspector event={event} status={event.status} debate={{}} onClose={vi.fn()} />);
  fireEvent.click(screen.getByRole('button', { name: 'Gate', exact: true }));
  expect(screen.getByText('One assertion failed.')).toBeTruthy();
  expect(screen.getAllByText('380ms')).toHaveLength(4);
});
