import { Route, Routes } from 'react-router-dom';
import { EmptyState } from '../ui';
import { Applied } from '../screens/Applied';
import { Health } from '../screens/Health';
import { Inbox } from '../screens/Inbox';
import { Jobs } from '../screens/Jobs';
import { Settings } from '../screens/Settings';
import { Today } from '../screens/Today';

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<Today />} />
      <Route path="/jobs" element={<Jobs />} />
      <Route path="/inbox" element={<Inbox />} />
      <Route path="/applied" element={<Applied />} />
      <Route path="/health" element={<Health />} />
      <Route path="/settings" element={<Settings />} />
      <Route path="*" element={<EmptyState title="Not found">There is nothing at this address.</EmptyState>} />
    </Routes>
  );
}
