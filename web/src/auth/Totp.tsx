import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { errorMessage } from '../data/errors';
import { Spinner } from '../ui';
import { AuthLayout, Field, INPUT, SignOutButton } from './AuthLayout';
import { useAuth } from './AuthProvider';

function CodeField({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return (
    <Field label="6-digit code">
      <input className={INPUT + ' tracking-widest'} inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}"
        maxLength={6} required value={value} onChange={(e) => onChange(e.target.value.replace(/\D/g, ''))} />
    </Field>
  );
}

function useVerify(factorId: string) {
  const { auth, refresh } = useAuth();
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true); setError(null);
    try {
      await auth.verifyTotp(factorId, code);
      await refresh();
    } catch (e) {
      setError(errorMessage(e));
      setCode('');
    } finally {
      setBusy(false);
    }
  };
  return { code, setCode, busy, error, submit };
}

/** Signed in with a password and a TOTP factor exists: ask for the current code. */
export function TotpChallenge({ email }: { email: string }) {
  const v = useVerify('');
  return (
    <AuthLayout title="Two-step check" intro={`Signed in as ${email}. Enter the code from your authenticator app.`}
      onSubmit={() => void v.submit()} busy={v.busy} error={v.error} submitLabel="Verify" footer={<SignOutButton>Use another account</SignOutButton>}>
      <CodeField value={v.code} onChange={v.setCode} />
    </AuthLayout>
  );
}

/** First sign-in: show the QR code from Supabase, confirm with a code. */
export function TotpEnroll({ email }: { email: string }) {
  const { auth } = useAuth();
  const enroll = useQuery({ queryKey: ['totp-enroll', email], queryFn: () => auth.enrollTotp(), staleTime: Infinity, gcTime: 0, retry: false });
  const factorId = enroll.data?.factorId ?? '';
  const v = useVerify(factorId);
  if (enroll.isPending) return <div className="grid h-full place-items-center"><Spinner label="Preparing your authenticator" /></div>;
  if (enroll.isError || !enroll.data) {
    return <AuthLayout title="Set up two-step" onSubmit={() => void enroll.refetch()} busy={false}
      error={errorMessage(enroll.error)} submitLabel="Try again" footer={<SignOutButton>Sign out</SignOutButton>}><span /></AuthLayout>;
  }
  const qr = enroll.data.qrSvg.startsWith('data:image/svg+xml') ? enroll.data.qrSvg : null;
  return (
    <AuthLayout title="Set up two-step" intro="Scan this code with an authenticator app, then enter the 6-digit code it shows."
      onSubmit={() => void v.submit()} busy={v.busy} error={v.error} submitLabel="Confirm and continue"
      footer={<SignOutButton>Sign out</SignOutButton>}>
      {qr && <img src={qr} alt="QR code for your authenticator app" width={168} height={168} className="mx-auto rounded bg-white" />}
      <p className="text-mut">Cannot scan? Enter this key by hand: <code className="select-all break-all text-fg">{enroll.data.secret}</code></p>
      <CodeField value={v.code} onChange={v.setCode} />
    </AuthLayout>
  );
}
