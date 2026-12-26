import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ExternalLink } from './Misc';
import { ToastProvider, useToast } from './Toast';
import { safeHttpUrl } from './cn';

function Trigger({ onUndo }: { onUndo: () => void }) {
  const toast = useToast();
  return <button onClick={() => toast.show({ message: 'Marked applied', action: { label: 'Undo', onAction: onUndo } })}>go</button>;
}

afterEach(() => vi.useRealTimers());

describe('toaster', () => {
  it('shows a message with Undo; Undo runs the action once and dismisses', async () => {
    const undo = vi.fn();
    render(<ToastProvider><Trigger onUndo={undo} /></ToastProvider>);
    await userEvent.click(screen.getByText('go'));
    expect(screen.getByText('Marked applied')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(undo).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Marked applied')).toBeNull();
  });

  it('dismisses itself, later when it carries an action', () => {
    vi.useFakeTimers();
    render(<ToastProvider><Trigger onUndo={() => {}} /></ToastProvider>);
    act(() => screen.getByText('go').click());
    act(() => { vi.advanceTimersByTime(5000); });
    expect(screen.getByText('Marked applied')).toBeInTheDocument();
    act(() => { vi.advanceTimersByTime(3500); });
    expect(screen.queryByText('Marked applied')).toBeNull();
  });
});

describe('links', () => {
  it('accepts only http(s)', () => {
    expect(safeHttpUrl('https://a.example/x')).toBe('https://a.example/x');
    expect(safeHttpUrl('javascript:alert(1)')).toBeNull();
    expect(safeHttpUrl('data:text/html,hi')).toBeNull();
    expect(safeHttpUrl('not a url')).toBeNull();
  });

  it('renders an unsafe url as text and a safe one with rel noopener noreferrer', () => {
    render(<><ExternalLink href="javascript:alert(1)">bad</ExternalLink><ExternalLink href="https://a.example">good</ExternalLink></>);
    expect(screen.queryByRole('link', { name: 'bad' })).toBeNull();
    const a = screen.getByRole('link', { name: 'good' });
    expect(a).toHaveAttribute('rel', 'noopener noreferrer');
    expect(a).toHaveAttribute('target', '_blank');
  });
});
