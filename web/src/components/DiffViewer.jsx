import { useState } from 'react';
import { Check, Copy } from 'lucide-react';

function parseDiff(text) {
  const rows = [];
  let oldNo = 0;
  let newNo = 0;
  let inHunk = false;
  let removed = [];
  let added = [];

  function flushChanges() {
    for (let index = 0; index < Math.max(removed.length, added.length); index++) {
      rows.push({ before: removed[index], after: added[index] });
    }
    removed = [];
    added = [];
  }

  for (const line of text.split('\n')) {
    const header = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (header) {
      flushChanges();
      oldNo = Number(header[1]);
      newNo = Number(header[2]);
      inHunk = true;
      rows.push({ heading: line });
    } else if (inHunk && line.startsWith('-')) {
      removed.push({ number: oldNo++, text: line.slice(1), changed: true });
    } else if (inHunk && line.startsWith('+')) {
      added.push({ number: newNo++, text: line.slice(1), changed: true });
    } else if (inHunk && line.startsWith(' ')) {
      flushChanges();
      rows.push({
        before: { number: oldNo++, text: line.slice(1) },
        after: { number: newNo++, text: line.slice(1) },
      });
    } else if (inHunk && line.startsWith('\\')) {
      flushChanges();
      rows.push({ heading: line });
    }
  }
  flushChanges();
  return rows;
}

export default function DiffViewer({ patchDiff, filename }) {
  const [copied, setCopied] = useState(false);
  const rows = parseDiff(patchDiff);
  if (!rows.length) return <p className="text-sm text-gray-600">No file changes recorded.</p>;

  async function copyDiff() {
    await navigator.clipboard.writeText(patchDiff);
    setCopied(true);
  }

  // Syntax highlighting helper for code lines
  const highlightSyntax = (text) => {

    // Basic keyword replacement for python/ts
    const keywords = ['import', 'from', 'def', 'class', 'return', 'if', 'else', 'raise', 'try', 'except', 'with', 'as', 'not', 'and', 'or', 'const', 'let', 'function'];
    const parts = text.split(/(\s+|[(),:]|"[^"]*"|'[^']*'|#[^\n]*)/);

    return (
      <span>
        {parts.map((part, idx) => {
          if (keywords.includes(part.trim())) {
            return <span key={idx} className="text-blue-600 font-semibold">{part}</span>;
          } else if (part.startsWith('"') || part.startsWith("'")) {
            return <span key={idx} className="text-emerald-700">{part}</span>;
          } else if (part.startsWith('#')) {
            return <span key={idx} className="text-gray-400 italic">{part}</span>;
          } else if (!isNaN(Number(part.trim())) && part.trim() !== '') {
            return <span key={idx} className="text-amber-600">{part}</span>;
          }
          return <span key={idx}>{part}</span>;
        })}
      </span>
    );
  };

  function renderLine(line, side) {
    const color = line?.changed
      ? side === 'before' ? 'bg-red-50 text-red-900' : 'bg-green-50 text-green-900'
      : 'bg-white text-gray-800';
    return (
      <td className={`border-r border-gray-200 px-2 align-top ${color}`}>
        {line && (
          <div className="flex whitespace-pre">
            <span aria-hidden="true" className="mr-3 w-8 shrink-0 select-none text-right text-gray-500">
              {line.number}
            </span>
            <span>{highlightSyntax(line.text)}</span>
          </div>
        )}
      </td>
    );
  }

  return (
    <section aria-label={`Changes to ${filename}`} className="overflow-hidden rounded-lg border border-gray-200">
      <div className="flex items-center justify-between gap-2 bg-gray-50 px-3 py-2 text-sm">
        <span className="font-mono font-medium">{filename}</span>
        {navigator.clipboard && (
          <button type="button" onClick={copyDiff} className="flex items-center gap-1 text-blue-700">
            {copied ? <Check size={14} /> : <Copy size={14} />}
            {copied ? 'Copied' : 'Copy diff'}
          </button>
        )}
      </div>
      <div className="max-h-96 overflow-auto">
        <table className="w-full min-w-max table-fixed text-left font-mono text-xs leading-5">
          <thead className="bg-gray-100 text-gray-700">
            <tr><th className="w-1/2 px-3 py-1">Before</th><th className="w-1/2 px-3 py-1">After</th></tr>
          </thead>
          <tbody>
            {rows.map((row, index) => (
              <tr key={index}>
                {row.heading
                  ? <td colSpan={2} className="bg-blue-50 px-3 text-blue-800">{row.heading}</td>
                  : <>{renderLine(row.before, 'before')}{renderLine(row.after, 'after')}</>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
