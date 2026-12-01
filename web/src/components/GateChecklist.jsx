import { CheckCircle2, XCircle } from 'lucide-react';

export default function GateChecklist({ title, gateResult }) {
  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5">
      <div className="mb-4 flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-gray-900">{title}</h3>
        <span className={`text-xs font-semibold ${gateResult.passed ? 'text-green-700' : 'text-red-700'}`}>
          {gateResult.passed ? 'Passed' : 'Failed'}
        </span>
      </div>
      <ul className="divide-y divide-gray-100">
        {gateResult.checks.map((item) => (
          <li key={item.check} className="flex items-center justify-between gap-2 py-2 text-xs">
            <span className="flex items-center gap-2 font-medium text-gray-800">
              {item.passed
                ? <CheckCircle2 aria-hidden="true" className="h-4 w-4 text-emerald-600" />
                : <XCircle aria-hidden="true" className="h-4 w-4 text-red-600" />}
              {item.check}
            </span>
            <span className={item.passed ? 'text-emerald-700' : 'text-red-700'}>
              {item.passed ? 'Passed' : 'Failed'}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
