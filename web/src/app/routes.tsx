import { Route, Routes } from 'react-router-dom';
import { EmptyState } from '../ui';

// Wave 2 replaces each placeholder element with the screen from ../screens/** (same paths).
function Placeholder({ name }: { name: string }) {
  return <EmptyState title={name}>This screen is not built yet.</EmptyState>;
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<Placeholder name="Today" />} />
      <Route path="/jobs" element={<Placeholder name="Jobs" />} />
      <Route path="/inbox" element={<Placeholder name="Inbox" />} />
      <Route path="/applied" element={<Placeholder name="Applied" />} />
      <Route path="/health" element={<Placeholder name="Health" />} />
      <Route path="/settings" element={<Placeholder name="Settings" />} />
      <Route path="*" element={<EmptyState title="Not found">There is nothing at this address.</EmptyState>} />
    </Routes>
  );
}
