function parseTimestamp(timestamp) {
  // SQLite returns UTC timestamps without a timezone suffix.
  return new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(timestamp) ? timestamp : `${timestamp}Z`);
}

export default function ActivityTimeline({ debate }) {
  const entries = [
    { id: 'created', label: 'Debate created', timestamp: debate.created_at },
    ...debate.rounds.map((round) => ({
      id: round.round_num,
      label: `Round ${round.round_num} recorded`,
      timestamp: round.created_at,
      verdict: round.reviewer_verdict,
    })),
  ];
  if (debate.status === 'completed' || debate.status === 'error') {
    entries.push({
      id: 'finished',
      label: debate.status === 'completed' ? 'Debate completed' : 'Debate ended with an error',
      timestamp: debate.updated_at,
    });
  }

  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm">
      <h2 className="mb-3 text-sm font-semibold text-gray-900">Activity timeline</h2>
      <ol className="space-y-3 border-l border-gray-200 pl-4 text-xs">
        {entries.map(({ id, label, timestamp, verdict }) => {
          const time = timestamp && parseTimestamp(timestamp);
          return (
            <li key={id}>
              <p className="font-medium text-gray-800">{label}</p>
              {verdict && <p className="text-gray-600">{verdict}</p>}
              {time && (
                <time dateTime={time.toISOString()} className="text-gray-500">
                  {time.toLocaleString()}
                </time>
              )}
            </li>
          );
        })}
      </ol>
    </section>
  );
}
