/** Error from either backend. `code` is a Postgres SQLSTATE where one applies: P0002 not found, 55000 wrong state,
 *  22023 invalid value; `network` for failed requests. */
export class ApiError extends Error {
  readonly code: string;
  constructor(message: string, code = '') {
    super(message);
    this.name = 'ApiError';
    this.code = code;
  }
}

export function errorMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}
