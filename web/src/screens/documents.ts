/** Base64 (as `document_content` returns it) to a PDF Blob. */
export function pdfBlob(b64: string): Blob {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Blob([bytes], { type: 'application/pdf' });
}

export const REVOKE_AFTER_MS = 60_000;

/** Open the new tab synchronously, inside the tap (an await first would lose the user gesture and the pop-up
 *  blocker would refuse it). `noopener` makes window.open return null by spec, so it cannot be used to detect a
 *  block: open plainly and cut the link to this page by hand. Returns null when the browser blocked the tab. */
export function openBlankTab(): Window | null {
  const w = window.open('', '_blank');
  if (!w) return null;
  try { w.opener = null; } catch { /* a tab that refuses the write is still usable */ }
  return w;
}

export interface PdfHandle { url: string; revoke: () => void }

/** Make a Blob URL of the PDF, point the already-open tab `w` (if any) at it, and revoke it after 60 s
 *  (or earlier through `revoke`). Nothing is cached or stored. The caller can offer `url` as a download link. */
export function showPdf(b64: string, w: Window | null): PdfHandle {
  const url = URL.createObjectURL(pdfBlob(b64));
  let done = false;
  const revoke = () => { if (!done) { done = true; URL.revokeObjectURL(url); } };
  setTimeout(revoke, REVOKE_AFTER_MS);
  if (w && !w.closed) w.location.href = url;
  return { url, revoke };
}
