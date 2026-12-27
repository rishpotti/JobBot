import type { ComponentType } from 'react';
import { AppliedIcon, HealthIcon, InboxIcon, JobsIcon, SettingsIcon, TodayIcon } from '../ui';

export interface NavItem { path: string; label: string; Icon: ComponentType }
export const NAV: NavItem[] = [
  { path: '/', label: 'Today', Icon: TodayIcon },
  { path: '/jobs', label: 'Jobs', Icon: JobsIcon },
  { path: '/inbox', label: 'Inbox', Icon: InboxIcon },
  { path: '/applied', label: 'Applied', Icon: AppliedIcon },
  { path: '/activity', label: 'Activity', Icon: HealthIcon },
  { path: '/settings', label: 'Settings', Icon: SettingsIcon },
];
