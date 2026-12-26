import { useState } from 'react';
import { errorMessage } from '../data/errors';
import { AuthLayout, Field, INPUT } from './AuthLayout';
import { useAuth } from './AuthProvider';

export function SignIn() {
  const { auth, refresh } = useAuth();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    setBusy(true); setError(null);
    try {
      await auth.signIn(email, password);
      await refresh();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthLayout title="Sign in" onSubmit={() => void submit()} busy={busy} error={error} submitLabel="Sign in">
      <Field label="Email">
        <input className={INPUT} type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} />
      </Field>
      <Field label="Password">
        <input className={INPUT} type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
      </Field>
    </AuthLayout>
  );
}
