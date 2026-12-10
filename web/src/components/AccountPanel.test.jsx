// @vitest-environment jsdom
import React from 'react';
import { afterEach, expect, test, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import AccountPanel from './AccountPanel';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

test('signup requires accepting policies before redirecting', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({
    install_url: 'https://github.com/apps/test/installations/new', terms_url: 'https://test/terms',
    privacy_url: 'https://test/privacy', plans: { free: { monthly_reviews: 25, concurrent_reviews: 2 }, pro: { monthly_reviews: 500 } },
  }) }));
  render(<AccountPanel apiKey="" setApiKey={() => {}} />);
  const signIn = await screen.findByRole('button', { name: 'Sign in with GitHub' });
  expect(signIn.disabled).toBe(true);
  fireEvent.click(screen.getByRole('checkbox'));
  expect(signIn.disabled).toBe(false);
});

test('OAuth callback exchanges state once on user action and clears the URL', async () => {
  window.history.replaceState(null, '', '/?onboarding=callback&code=code123&state=state123');
  const setApiKey = vi.fn();
  const fetcher = vi.fn().mockImplementation(async (path) => ({
    ok: path !== '/onboarding', json: async () => ({ api_key: 'new-private-key' }),
  }));
  vi.stubGlobal('fetch', fetcher);
  render(<AccountPanel apiKey="" setApiKey={setApiKey} />);
  expect(window.location.search).not.toContain('code=');
  fireEvent.click(screen.getByRole('button', { name: 'Finish GitHub sign-in' }));
  await waitFor(() => expect(setApiKey).toHaveBeenCalledWith('new-private-key'));
  const call = fetcher.mock.calls.find(([path]) => path === '/onboarding/github/complete');
  expect(JSON.parse(call[1].body)).toEqual({ code: 'code123', state: 'state123' });
  expect(call[1].credentials).toBe('same-origin');
});
