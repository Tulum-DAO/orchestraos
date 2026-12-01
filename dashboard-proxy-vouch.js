// dashboard-proxy-vouch.js: did the front login proxy (combo-proxy) vouch for this request?
//
// combo-proxy authenticates a tailnet caller, then stamps `x-orchestra-proxy-auth: <shared secret>` plus its own
// x-orchestra-user. A bare x-orchestra-user proves nothing (any client can send it), so the secret is what is checked:
// loopback peer only, a named user, timing-safe, against the same file combo reads (ORCHESTRA_PROXY_AUTH_FILE,
// default ~/.secrets/orchestra-proxy-auth.secret), read per call. The same rule as the API's lib/combo-vouch.ts.
// A vouched request may open the web terminal (a shell into a seat's pane), so every refusal path is tested.
"use strict";
const fs = require("fs");
const os = require("os");
const path = require("path");
const crypto = require("crypto");

const LOOPBACK = ["127.0.0.1", "::1", "::ffff:127.0.0.1"];

function proxyAuthFile(env = process.env) {
  return env.ORCHESTRA_PROXY_AUTH_FILE || path.join(os.homedir(), ".secrets", "orchestra-proxy-auth.secret");
}

/** The secret, or "" when the file is missing, empty, or readable by group or others (a shared secret others can read
 *  vouches for nobody). */
function readSecret(file) {
  try {
    if (fs.statSync(file).mode & 0o077) return "";
    return fs.readFileSync(file, "utf8").trim();
  } catch { return ""; }
}

/** Timing-safe equality of two strings by their UTF-8 BYTES. Never throws: unequal byte lengths are simply unequal. */
function safeEqual(got, want) {
  const a = Buffer.from(String(got));
  const b = Buffer.from(String(want));
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function comboProxyVouched(req, file = proxyAuthFile()) {
  const peer = req.socket && req.socket.remoteAddress;
  if (!LOOPBACK.includes(peer)) return false;
  const got = String(req.headers["x-orchestra-proxy-auth"] || "");
  if (!got || !req.headers["x-orchestra-user"]) return false;
  const want = readSecret(file);
  if (!want) return false;
  // Compare BYTES: a header byte >= 0x80 reads as one latin1 char but encodes to two UTF-8 bytes, so equal string
  // lengths do not mean equal buffers, and timingSafeEqual throws on unequal lengths (in the upgrade handler, a crash).
  return safeEqual(got, want);
}

module.exports = { comboProxyVouched, proxyAuthFile, safeEqual };
