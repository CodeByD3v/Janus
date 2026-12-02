import { useEffect, useState } from 'react';
import ActivityTimeline from './ActivityTimeline';
import DiffViewer from './DiffViewer';
import GateChecklist from './GateChecklist';

export default function LiveDebateView({ debateId, apiKey, isAdmin, onBack }) {
  const [debate, setDebate] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    const url = `${isAdmin ? '/admin' : ''}/debates/${encodeURIComponent(debateId)}`;
    const options = {
      headers: { 'X-API-Key': apiKey },
      signal: controller.signal,
    };
    setDebate(null);
    setError('');

    async function loadDebate() {
      const detail = await fetch(url, options);
      if (!detail.ok) throw new Error(`Could not load debate (HTTP ${detail.status}).`);
      const original = await detail.json();
      if (controller.signal.aborted) return;
      setDebate(original);
      if (original.status === 'completed' || original.status === 'error') return;

      const stream = await fetch(`${url}/stream`, options);
      if (!stream.ok || !stream.body) throw new Error('Could not open the live debate stream.');

      const reader = stream.body.pipeThrough(new TextDecoderStream()).getReader();
      let pending = '';
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (controller.signal.aborted) return;
          if (done) throw new Error('Live updates disconnected. Reopen this debate to reconnect.');

          // Janus frames each SSE message with an empty line.
          const messages = (pending + value).split('\n\n');
          pending = messages.pop();
          for (const message of messages) {
            const [event, data] = message.split('\n', 2);
            if (!data?.startsWith('data: ')) continue;
            const payload = JSON.parse(data.slice(6));
            if (event === 'event: error') throw new Error(payload.detail);
            if (event === 'event: session_complete') {
              setDebate((current) => ({ ...current, ...payload }));
              return;
            }
            if (event === 'event: round') {
              setDebate((current) => {
                const rounds = current.rounds.filter((round) => round.round_num !== payload.round_num);
                rounds.push(payload);
                rounds.sort((a, b) => a.round_num - b.round_num);
                return { ...current, rounds };
              });
            }
          }
        }
      } finally {
        await reader.cancel().catch(() => {});
        reader.releaseLock();
      }
    }

    loadDebate().catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message);
    });
    return () => controller.abort();
  }, [debateId, apiKey, isAdmin]);

  return (
    <div className="max-w-[1240px] mx-auto px-4 py-6">
      <button onClick={onBack} className="mb-4 text-sm font-medium text-blue-700 hover:underline">
        Back to debates
      </button>
      {error && <p role="alert" className="mb-4 text-sm text-red-700">{error}</p>}
      {!debate && !error && <p role="status">Loading debate…</p>}
      {debate && (
        <>
          <header className="mb-6">
            <p className="text-sm text-gray-600">
              {debate.pr_repo || debate.repo_ref}
              {debate.pr_number && ` · PR #${debate.pr_number}`}
              {` · ${debate.target_file}`}
            </p>
            <h1 className="my-2 text-2xl font-bold text-gray-900">{debate.ticket}</h1>
            <p className="text-sm font-semibold capitalize">{debate.status}</p>
            {debate.error_message && <p className="mt-2 text-sm text-red-700">{debate.error_message}</p>}
          </header>
          <div className="grid gap-6 lg:grid-cols-3">
            <section className="space-y-4 lg:col-span-2" aria-label="Debate rounds">
              {!debate.rounds.length && <p className="text-sm text-gray-600">No rounds recorded yet.</p>}
              {debate.rounds.map((round) => (
                <article key={round.round_num} className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm">
                  <div className="mb-4 flex flex-wrap items-baseline justify-between gap-2">
                    <h2 className="font-semibold text-gray-900">Round {round.round_num}</h2>
                    {round.reviewer_verdict && (
                      <span className="text-xs font-medium text-gray-600">{round.reviewer_verdict}</span>
                    )}
                  </div>
                  {round.reviewer_text && (
                    <div className="mb-4">
                      <h3 className="mb-1 text-sm font-semibold">Reviewer</h3>
                      <p className="whitespace-pre-wrap break-words text-sm text-gray-700">{round.reviewer_text}</p>
                    </div>
                  )}
                  {(round.patch_diff != null || round.patch_text) && (
                    <div className="mb-4">
                      <h3 className="mb-1 text-sm font-semibold">Patcher</h3>
                      {round.patch_diff != null
                        ? <DiffViewer patchDiff={round.patch_diff} filename={debate.target_file} />
                        : <pre className="overflow-auto rounded-lg bg-gray-50 p-3 text-xs">{round.patch_text}</pre>}
                    </div>
                  )}
                  {round.gate_result?.checks?.length > 0 && (
                    <GateChecklist title={`Round ${round.round_num} gate`} gateResult={round.gate_result} />
                  )}
                </article>
              ))}
            </section>
            <aside className="space-y-4">
              <ActivityTimeline debate={debate} />
              {debate.final_gate?.checks?.length > 0 && (
                <GateChecklist title="Final gate" gateResult={debate.final_gate} />
              )}
            </aside>
          </div>
        </>
      )}
    </div>
  );
}
