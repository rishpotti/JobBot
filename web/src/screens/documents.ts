/** Base64 (as `document_content` returns it) to a PDF Blob. */
export function pdfBlob(b64: string): Blob {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Blob([bytes], { type: 'application/pdf' });
}

export const REVOKE_AFTER_MS = 60_000;

/** Open a PDF in a new tab through a Blob URL, revoked after 60 s. Nothing is cached or stored.
 *  Returns false when the browser blocked the new tab (the caller offers a button, a user gesture). */
export function openPdf(b64: string): boolean {
  const url = URL.createObjectURL(pdfBlob(b64));
  const w = window.open(url, '_blank', 'noopener');
  setTimeout(() => URL.revokeObjectURL(url), REVOKE_AFTER_MS);
  return w !== null;
}
