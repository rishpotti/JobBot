import type { ButtonHTMLAttributes, ReactNode } from 'react';
import { cn } from './cn';

type Variant = 'primary' | 'secondary' | 'ghost' | 'danger';
const VARIANTS: Record<Variant, string> = {
  primary: 'bg-acc-solid text-white border-transparent hover:brightness-110',
  secondary: 'bg-card text-fg border-line hover:border-link',
  ghost: 'bg-transparent text-fg border-transparent hover:bg-card',
  danger: 'bg-card text-err border-err hover:brightness-110',
};
const BASE = 'inline-flex items-center justify-center gap-2 rounded-md border px-3 font-medium cursor-pointer ' +
  'min-h-11 md:min-h-9 disabled:opacity-50 disabled:cursor-default';

export function Button({ variant = 'secondary', className, type = 'button', ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant }) {
  return <button type={type} className={cn(BASE, VARIANTS[variant], className)} {...rest} />;
}

/** Icon-only button: `label` is required (it is the accessible name). */
export function IconButton({ label, children, className, type = 'button', ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { label: string; children: ReactNode }) {
  return (
    <button type={type} aria-label={label} title={label} {...rest}
      className={cn('inline-flex items-center justify-center rounded-md border border-transparent text-fg size-11 md:size-9 ' +
        'cursor-pointer hover:bg-card hover:border-line disabled:opacity-50', className)}>
      {children}
    </button>
  );
}
