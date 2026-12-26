export type Section = 'hot' | 'top_fit' | 'ready' | 'manual' | 'needs' | 'applied' | 'below' | 'new' | 'other';
export type JobAction = 'applied' | 'skip' | 'manual' | 'ready' | 'undo';
export interface JobRow { posting_id: number; job_key: string; company: string; title: string; location: string;
  region: string; url: string; ats: string; source: string; posted_at: string; scraped_at: string;
  salary_min: string; salary_max: string; salary_currency: string; status: string; fit_score: number | null;
  pay_score: number | null; priority: number | null; fit_notes: string; must_haves: string; nice_to_haves: string;
  missing_reqs: string; tailor_decision: string; coverage: string; resume_file: string; cover_letter_file: string;
  apply_notes: string; needs_human_reason: string; confirmation: string; outcome: string; outcome_date: string;
  my_notes: string; applied_at: string | null; hot: boolean; archived: boolean; section: Section; version: number;
  updated_at: string }
export interface QuestionRow { id: number; job_key: string; company: string; question: string; field_type: string;
  options: string; answer: string; asked_at: string; answered_at: string | null; copied_to_bank: boolean }
export interface RunRow { id: number; run_at: string; mode: string; slot: string; status: 'ok' | 'error';
  note: string; rows_written: number; errors: string; duration_s: number }
export interface DataApi {
  listJobs(opts?: { sections?: Section[]; includeArchived?: boolean }): Promise<JobRow[]>;
  jobDescription(postingId: number): Promise<string>;
  act(jobKey: string, action: JobAction): Promise<string>;          // resolves to the new status
  listQuestions(opts?: { openOnly?: boolean }): Promise<QuestionRow[]>;
  answerQuestion(id: number, answer: string): Promise<QuestionRow>;
  listRuns(limit?: number): Promise<RunRow[]>;
  subscribe(onChange: (table: 'user_jobs' | 'questions' | 'runs') => void): () => void;  // returns unsubscribe
}
export interface AuthApi {
  session(): Promise<{ email: string; aal: 'aal1' | 'aal2'; hasTotp: boolean } | null>;
  signIn(email: string, password: string): Promise<void>;
  enrollTotp(): Promise<{ factorId: string; qrSvg: string; secret: string }>;
  verifyTotp(factorId: string, code: string): Promise<void>;      // enroll confirm or sign-in challenge
  signOut(scope: 'local' | 'global'): Promise<void>;
  onChange(cb: () => void): () => void;
}
