export const env = {
  fakeBackend: import.meta.env.VITE_FAKE_BACKEND === '1',
  supabaseUrl: (import.meta.env.VITE_SUPABASE_URL as string | undefined) ?? '',
  publishableKey: (import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY as string | undefined) ?? '',
};
