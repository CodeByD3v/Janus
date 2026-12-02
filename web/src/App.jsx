import React, { useState } from 'react';
import { Workflow } from 'lucide-react';
import WorkflowGraph from './workflow/WorkflowGraph';
import Navbar from './components/Navbar';
import CustomerDashboard from './components/CustomerDashboard';
import AdminConsole from './components/AdminConsole';
import LiveDebateView from './components/LiveDebateView';

export default function App() {
  const [activeSurface, setActiveSurface] = useState('customer'); // 'customer' | 'admin'
  const [selectedDebateId, setSelectedDebateId] = useState(null);
  const [apiKey, setApiKey] = useState('');
  const [showDemo, setShowDemo] = useState(false);

  return (
    <div className="min-h-screen bg-[#f6f7f9] text-[#111827]">
      <Navbar
        activeSurface={activeSurface}
        setActiveSurface={(surface) => {
          setActiveSurface(surface);
          setSelectedDebateId(null);
          setShowDemo(false);
        }}
        apiKey={apiKey}
        setApiKey={setApiKey}
      />

      <main>
        {showDemo ? (
          <div className="mx-auto max-w-[1520px] px-4 py-6 sm:px-6">
            <WorkflowGraph demo onBack={() => setShowDemo(false)} />
          </div>
        ) : selectedDebateId ? (
          <LiveDebateView
            key={selectedDebateId}
            debateId={selectedDebateId}
            isAdmin={activeSurface === 'admin'}
            apiKey={apiKey}
            onBack={() => setSelectedDebateId(null)}
          />
        ) : activeSurface === 'customer' ? (
          <CustomerDashboard
            apiKey={apiKey}
            onSelectDebate={(id) => setSelectedDebateId(id)}
            extraAction={<button type="button" className="wf-demo-link" onClick={() => setShowDemo(true)}>
              <Workflow size={15} /> Workflow demo
            </button>}
          />
        ) : (
          <AdminConsole
            apiKey={apiKey}
            onSelectDebate={(id) => setSelectedDebateId(id)}
          />
        )}
      </main>
    </div>
  );
}
