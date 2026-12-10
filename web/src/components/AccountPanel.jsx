import { useEffect, useState } from 'react';

const button = 'rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium disabled:opacity-50';

export default function AccountPanel({ apiKey, setApiKey }) {
  const [callback] = useState(() => Object.fromEntries(new URLSearchParams(window.location.search)));
  const [installation, setInstallation] = useState(callback.installation_id || '');
  const [accepted, setAccepted] = useState(false);
  const [info, setInfo] = useState(null);
  const [account, setAccount] = useState(null);
  const [newKey, setNewKey] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState('');

  useEffect(() => {
    // Keep OAuth codes and state out of subsequent navigation/referrers.
    if (callback.code || callback.state) window.history.replaceState(null, '', '/?account=signup');
    const controller = new AbortController();
    fetch('/onboarding', { signal: controller.signal }).then(async (response) => {
      if (response.ok) setInfo(await response.json());
    }).catch(() => {});
    return () => controller.abort();
  }, [callback]);

  useEffect(() => {
    setAccount(null);
    if (!apiKey) return;
    const controller = new AbortController();
    fetch('/account', { headers: { 'X-API-Key': apiKey }, signal: controller.signal })
      .then(async (response) => {
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || 'Could not load account');
        setAccount(data);
      }).catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, [apiKey]);

  async function post(path, body = {}) {
    const response = await fetch(path, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(apiKey ? { 'X-API-Key': apiKey } : {}) },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed. Check your entries.');
    return data;
  }

  async function act(action) {
    setError(''); setNotice(''); setBusy(true);
    try { await action(); } catch (failure) { setError(failure.message); }
    finally { setBusy(false); }
  }

  function receiveKey(data) {
    setNewKey(data.api_key); setApiKey(data.api_key);
    setNotice('Save your new key securely. Previous self-serve keys have been revoked.');
  }

  return (
    <section className="mx-auto max-w-3xl space-y-6 px-6 py-8">
      <h1 className="text-2xl font-bold">Your Janus account</h1>
      {error && <p role="alert" className="text-red-700">{error}</p>}
      {notice && <p role="status" className="text-green-800">{notice}</p>}
      {newKey && <div className="space-y-2 rounded-xl border border-blue-200 bg-blue-50 p-4">
        <label htmlFor="new-api-key" className="block font-medium">New API key — shown once</label>
        <input id="new-api-key" type="password" readOnly value={newKey} className="w-full rounded border p-2 font-mono" />
        <button className={button} onClick={() => act(async () => {
          await navigator.clipboard.writeText(newKey); setNotice('API key copied.');
        })}>Copy key</button>
        <button className={`${button} ml-2`} onClick={() => setNewKey('')}>Hide key</button>
      </div>}

      {!apiKey && <div className="space-y-4 rounded-xl border border-gray-200 bg-white p-6">
        <h2 className="text-lg font-semibold">Connect GitHub</h2>
        {info ? <>
          <p>Install Janus, then sign in as the account owner or an organization administrator to get your API key.</p>
          <a href={info.install_url} className="inline-block text-blue-700 underline">Install the GitHub App</a>
          <form className="space-y-4" onSubmit={(event) => {
            event.preventDefault();
            act(async () => {
              const data = await post('/onboarding/github/start', { installation_id: Number(installation), accept_terms: accepted });
              window.location.assign(data.authorization_url);
            });
          }}>
            <label className="block">Installation ID
              <input type="number" required min="1" value={installation} onChange={(event) => setInstallation(event.target.value)}
                className="mt-1 block w-full rounded border p-2" />
            </label>
            <label className="flex items-start gap-2">
              <input type="checkbox" checked={accepted} onChange={(event) => setAccepted(event.target.checked)} />
              <span>I accept the <a className="text-blue-700 underline" href={info.terms_url}>terms</a> and
                {' '}<a className="text-blue-700 underline" href={info.privacy_url}>privacy policy</a>.</span>
            </label>
            <button disabled={busy || !accepted} className={button}>Sign in with GitHub</button>
          </form>
          <p className="text-sm text-gray-600">Free: {info.plans.free.monthly_reviews} reviews per UTC calendar month,
            {' '}{info.plans.free.concurrent_reviews} queued or running at once. Pro: {info.plans.pro.monthly_reviews} per month.
            Subscription pricing is shown before payment in Stripe Checkout.</p>
        </> : <p>Public signup is unavailable. You can enter an operator-provided key in API Key Settings.</p>}
        {callback.code && callback.state && <button disabled={busy} className={button} onClick={() => act(async () => {
          receiveKey(await post('/onboarding/github/complete', { code: callback.code, state: callback.state }));
        })}>Finish GitHub sign-in</button>}
      </div>}

      {account && <>
        <div className="space-y-4 rounded-xl border border-gray-200 bg-white p-6">
          <h2 className="text-lg font-semibold">Usage and subscription</h2>
          <p>{account.tenant_id} · {account.tier} plan</p>
          <p>{account.reviews_used} / {account.monthly_reviews} reviews used in {account.usage_month} (UTC).</p>
          <p>Up to {account.concurrent_reviews} reviews queued or running at once.</p>
          <p className="text-sm text-gray-600">Trigger a review with <code>/janus review</code> on an installed repository’s PR.</p>
          <div className="flex flex-wrap gap-2">
            {info?.billing_available && <button disabled={busy} className={button} onClick={() => act(async () => {
              const data = await post('/account/billing/checkout'); window.location.assign(data.url);
            })}>Subscribe to Pro</button>}
            <button disabled={busy} className={button} onClick={() => act(async () => {
              const data = await post('/account/billing/portal'); window.location.assign(data.url);
            })}>Manage billing</button>
            <button disabled={busy} className={button} onClick={() => act(async () => receiveKey(await post('/account/keys/rotate')))}>Rotate API key</button>
          </div>
        </div>
        <div className="space-y-3 rounded-xl border border-red-200 bg-white p-6">
          <h2 className="text-lg font-semibold">Delete account data</h2>
          <p className="text-sm">Deletes stored reviews, patches, and credentials. Cancel billing and let active reviews finish first.
            Minimal account and billing identifiers remain for abuse prevention and accounting. GitHub commits and comments remain on GitHub.</p>
          <label className="block">Type {account.tenant_id} to confirm
            <input value={confirmation} onChange={(event) => setConfirmation(event.target.value)} className="mt-1 block w-full rounded border p-2" />
          </label>
          <button disabled={busy || confirmation !== account.tenant_id} className={`${button} text-red-700`} onClick={() => act(async () => {
            await post('/account/delete', { confirmation });
            setApiKey(''); setNewKey(''); setNotice('Account data deleted.');
          })}>Delete account data</button>
        </div>
      </>}
      {info && <p className="text-sm text-gray-600">Abuse or privacy concerns: {info.abuse_contact}</p>}
    </section>
  );
}
