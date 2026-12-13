/** Display names for uploaded files, shared by the upload route and agent-send (no side effects on import:
 *  routes/uploads.ts creates the uploads directory when loaded). */

// Display-name sanitization (SPEC_ios-attach §B.3, REQUIRED): originalname is
// user-controlled text that will ride inside the [attached: "…"] marker of an
// injected message. Strip ALL control chars (a filename must never break out of
// its marker line), swap double quotes (grammar integrity), collapse
// whitespace, cap at 80 chars middle-ellipsized. Display-only — never a path.
export function sanitizeDisplayName(name: string): string {
  let s = String(name || '');
  // Multipart senders (URLSession, curl) may percent-encode the filename —
  // "Photo%20Aug9.jpg" reached prod 2026-08-09. Decode BEFORE sanitizing so
  // the display name is human again; decode failures keep the raw string.
  try { if (/%[0-9A-Fa-f]{2}/.test(s)) s = decodeURIComponent(s); } catch { /* keep raw */ }
  s = s
    // eslint-disable-next-line no-control-regex
    // C0 + C1 controls (U+0085 NEL is a line break to Swift), line/paragraph separators, and the bidi overrides and
    // isolates that can make a name read as something else ("inv\u202Efdp.exe").
    .replace(/[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g, '')
    .replace(/"/g, "'")
    .replace(/\s+/g, ' ')
    .trim();
  if (s.length > 80) s = s.slice(0, 38) + '…' + s.slice(-38);
  return s;
}
