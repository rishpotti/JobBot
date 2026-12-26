import * as RadixDialog from '@radix-ui/react-dialog';
import type { ReactNode } from 'react';
import { cn } from './cn';
import { IconButton } from './Button';

interface Props { open: boolean; onOpenChange: (open: boolean) => void; title: string; description?: string; children: ReactNode }

function Shell({ open, onOpenChange, title, description, children, panel }: Props & { panel: string }) {
  return (
    <RadixDialog.Root open={open} onOpenChange={onOpenChange}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="fixed inset-0 z-40 bg-black/60" />
        <RadixDialog.Content className={cn('fixed z-40 flex flex-col border-line bg-bg text-fg shadow-xl', panel)} {...(description ? {} : { 'aria-describedby': undefined })}>
          <div className="flex items-center justify-between gap-2 border-b border-line px-4 py-2">
            <RadixDialog.Title className="text-base font-semibold">{title}</RadixDialog.Title>
            <RadixDialog.Close asChild><IconButton label="Close">×</IconButton></RadixDialog.Close>
          </div>
          {description && <RadixDialog.Description className="px-4 pt-2 text-mut">{description}</RadixDialog.Description>}
          <div className="min-h-0 flex-1 overflow-y-auto p-4">{children}</div>
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

/** Right pane on desktop, full-height sheet on phones. */
export function Drawer(p: Props) {
  return <Shell {...p} panel="inset-0 md:inset-y-0 md:left-auto md:right-0 md:w-[32rem] md:border-l" />;
}

export function Dialog(p: Props) {
  return <Shell {...p} panel="left-1/2 top-1/2 max-h-[85vh] w-[min(32rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 rounded-lg border" />;
}
