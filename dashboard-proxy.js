const http = require("http");
const fs = require("fs");
const path = require("path");
const { URL } = require("url");
const { execFileSync } = require("child_process");
const crypto = require("crypto");
const { WebSocketServer } = require("ws");
const { wsOriginDecision } = require("./dashboard-ws-origin");
const { comboProxyVouched, safeEqual } = require("./dashboard-proxy-vouch");
const { attachTerminalKeepalive } = require("./dashboard-terminal-keepalive");
const { listedLoginShell } = require("./dashboard-login-shells");
const { allowedLogins } = require("./dashboard-tailscale-users");
let pty = null;
try { pty = require("node-pty"); } catch (e) { console.warn("dashboard-proxy: node-pty not installed — web terminal disabled (npm install node-pty to enable)"); }

const DASHBOARD_DIR = path.join(__dirname, "dashboard", "dist");
const PORT = parseInt(process.env.ORCHESTRA_DASHBOARD_PORT || "8891", 10);
const MAC_SSH_TARGET = (process.env.ORCHESTRA_MAC_SSH_USER || "") + "@" + (process.env.ORCHESTRA_MAC_TAILSCALE_IP || "");
const MIME = { ".html":"text/html",".js":"application/javascript",".css":"text/css",".json":"application/json",".png":"image/png",".svg":"image/svg+xml",".ico":"image/x-icon",".woff2":"font/woff2",".woff":"font/woff",".webmanifest":"application/manifest+json",".map":"application/json" };

function getVpsAgents(){try{const o=execFileSync("tmux",["list-sessions","-F","#{session_name}"],{encoding:"utf-8",timeout:5000});const s=o.trim().split("\n").filter(x=>x.trim());return{agents:s.map(x=>({id:"vps:"+x,tier:"T2",name:x,machine:"vps",tmux_session:x,always_on:false,status:"running",current_task:null,tmux_alive:true,alive:true,inbox_count:0,machine_status:"online"})),total:s.length,online:s.length,mac_status:"offline"};}catch{return{agents:[],total:0,online:0,mac_status:"offline"};}}
function getVpsOutput(s,n){try{const o=execFileSync("tmux",["capture-pane","-t",s,"-p","-S","-"+n],{encoding:"utf-8",timeout:5000});return{agent_id:s,session:s,lines:o.trim().split("\n"),raw:o.trim()};}catch{return{agent_id:s,session:s,lines:[],raw:"",error:"not found"};}}
function injectVps(s,t){try{execFileSync("tmux",["send-keys","-t",s,t,"Enter"],{timeout:5000});return{injected:true};}catch(e){return{injected:false,error:e.message};}}



function serveStatic(req,res){const up=req.url.split("?")[0];const fp=path.join(DASHBOARD_DIR,up==="/"?"index.html":up);if(!fp.startsWith(DASHBOARD_DIR)){res.writeHead(403);res.end("Forbidden");return;}if(fs.existsSync(fp)&&fs.statSync(fp).isFile()){const e=path.extname(fp);const h={"Content-Type":MIME[e]||"application/octet-stream"};h["Cache-Control"]=e===".html"?"no-cache, no-store, must-revalidate":"public, max-age=31536000, immutable";const ae=(req.headers["accept-encoding"]||"");if(ae.includes("gzip")&&fs.existsSync(fp+".gz")){h["Content-Encoding"]="gzip";res.writeHead(200,h);res.end(fs.readFileSync(fp+".gz"));}else{res.writeHead(200,h);res.end(fs.readFileSync(fp));}return;}if(up.startsWith("/assets/")){res.writeHead(404);res.end("Not found");return;}try{res.writeHead(200,{"Content-Type":"text/html","Cache-Control":"no-cache"});res.end(fs.readFileSync(path.join(DASHBOARD_DIR,"index.html")));}catch{res.writeHead(404);res.end("Not found");}}

const API_HOST = process.env.ORCHESTRA_API_HOST || "127.0.0.1";
const API_PORT = parseInt(process.env.ORCHESTRA_API_PORT || "8888", 10);
const VPS_API = "http://" + API_HOST + ":" + API_PORT;
// Pairing is the sole unauthenticated gateway exchange.  A served public dashboard
// must proxy this exact POST to its own loopback watch gateway so a native client
// can redeem an orc1_ code without being handed a raw gateway port.  Never infer
// a remote gateway here: this process and the gateway share one VPS.
const GATEWAY_URL = (process.env.WATCH_GATEWAY_URL ||
  ("http://127.0.0.1:" + (process.env.WATCH_GATEWAY_PORT || "8890"))).replace(/\/$/, "");
// x-forwarded-host preserves the address the BROWSER used. `host` below is rewritten to the
// upstream, so without this the API cannot tell a same-origin request from a foreign one
// and logs every request from this very dashboard as a blocked origin (2026-09-29).
/* Who is on the other end of THIS connection ('<ip>|<port>|<our port>'): the API resolves it to a process, so an
   agent answering its own permission card through the dashboard is refused (plan Task 7a). Always overwrites a
   client's copy. */
function orchestraPeer(req){const s=req.socket||{};return `${s.remoteAddress||""}|${s.remotePort||""}|${s.localPort||""}`;}
function proxyTo(base,req,res,timeoutMs){const u=base+req.url;const o=new URL(u);const fwdHost=req.headers["x-forwarded-host"]||req.headers.host;const fwdProto=req.headers["x-forwarded-proto"]||(req.socket&&req.socket.encrypted?"https":"http");const opts={hostname:o.hostname,port:o.port,path:o.pathname+(o.search||""),method:req.method,headers:{...req.headers,host:o.host,"x-forwarded-host":fwdHost,"x-forwarded-proto":fwdProto,"x-orchestra-peer":orchestraPeer(req)},timeout:(timeoutMs==null?PROXY_TIMEOUT_MS:timeoutMs)};const p=http.request(opts,(r)=>{const h={...r.headers};delete h["keep-alive"];delete h["connection"];/* hop-by-hop: they describe the API's connection to us, not ours to the browser (RFC 9110 7.6.1) */res.writeHead(r.statusCode,h);r.pipe(res);/* the API died mid-response (a restart, a crash, the socket timeout): a pipe never ends its destination when the source dies, so end ours, or the browser keeps a silent open stream and EventSource never reconnects (2026-12-01) */r.on("close",()=>{if(!r.complete&&!res.writableFinished)res.destroy();});});p.on("error",(e)=>{if(res.headersSent){res.destroy();return;}res.writeHead(502,{"Content-Type":"application/json"});res.end(JSON.stringify({error:"upstream unreachable",detail:e.message}));});p.on("timeout",()=>{p.destroy();});/* the browser left before the response ended (a live stream never ends on its own): end ours to the API, or it keeps serving, and polling for, a page nobody has open */res.on("close",()=>{if(!res.writableFinished)p.destroy();});req.pipe(p);}
// The ordinary socket idle timeout of a proxied request. ORCHESTRA_PROXY_API_TIMEOUT_MS shortens it for tests only.
const PROXY_TIMEOUT_MS=(Number(process.env.ORCHESTRA_PROXY_API_TIMEOUT_MS)>0)?Number(process.env.ORCHESTRA_PROXY_API_TIMEOUT_MS):30000;
// POST /api/agents/:id/wake sends nothing until a parked seat is up (~15-25 s; the API gives its resume helper 150 s,
// api/src/routes/agents.ts): wait longer than the API, so the chat hears "resumed" or the helper's own reason, never a
// 502 "upstream unreachable" for a wake that is still landing.
const WAKE_PROXY_TIMEOUT_MS=160000;
function isWake(req){return req.method==="POST"&&/^\/api\/agents\/[^/?]+\/wake(\?|$)/.test(req.url||"");}
// PUT /api/agents/:id/model can take a /model and an /effort, each confirmed by the CLI (api/src/lib/agentModelPut.ts
// MODEL_PUT_TIMEOUT_MS): wait longer than the API does for it, so the picker hears its answer.
const MODEL_PUT_PROXY_TIMEOUT_MS=60000;
function isModelPut(req){return req.method==="PUT"&&/^\/api\/agents\/[^/?]+\/model(\?|$)/.test(req.url||"");}
// POST /api/agents/:id/menu-submit waits while the gateway replays a multi-part answer key by key (the API waits 60 s,
// api/src/routes/agents.ts MENU_SUBMIT_PROXY_TIMEOUT_MS): wait longer than the API, so the card hears the API's answer
// and never a 502 "upstream unreachable" for an answer that is still landing.
const MENU_SUBMIT_PROXY_TIMEOUT_MS=65000;
function isMenuSubmit(req){return req.method==="POST"&&/^\/api\/agents\/[^/?]+\/menu-submit(\?|$)/.test(req.url||"");}
// POST /api/secrets/:id/submit (the secure form) can wait up to 75 s for its store's verdict on a locked approvals db
// (api/src/routes/secrets.ts SECRET_STORE_TIMEOUT_MS): wait longer, so the form hears "stored" or the store's own
// refusal, never a 502 for a value that is still landing.
const SECRET_SUBMIT_PROXY_TIMEOUT_MS=90000;
function isSecretSubmit(req){return req.method==="POST"&&/^\/api\/secrets\/[^/?]+\/submit(\?|$)/.test(req.url||"");}
// POST /api/auth/code waits for the Claude sign-in to finish and for a real Claude answer (the API waits 200 s,
// api/src/routes/claude-auth.ts), and POST /api/auth/start for the sign-in link (45 s): wait longer than the API, so
// the sign-in panel hears signed_in or the reason, never a 502 for a sign-in that is still landing.
const AUTH_CODE_PROXY_TIMEOUT_MS=210000;
const AUTH_START_PROXY_TIMEOUT_MS=50000;
function isAuthCode(req){return req.method==="POST"&&(req.url||"").split("?")[0]==="/api/auth/code";}
function isAuthStart(req){return req.method==="POST"&&(req.url||"").split("?")[0]==="/api/auth/start";}
function isStatusStream(req){return req.method==="GET"&&(req.url||"").split("?")[0]==="/api/status/stream";}
function proxyToLocal(req,res){if(isStatusStream(req))return proxyTo(VPS_API,req,res,0);proxyTo(VPS_API,req,res,isModelPut(req)?MODEL_PUT_PROXY_TIMEOUT_MS:isSecretSubmit(req)?SECRET_SUBMIT_PROXY_TIMEOUT_MS:isMenuSubmit(req)?MENU_SUBMIT_PROXY_TIMEOUT_MS:isWake(req)?WAKE_PROXY_TIMEOUT_MS:isAuthCode(req)?AUTH_CODE_PROXY_TIMEOUT_MS:isAuthStart(req)?AUTH_START_PROXY_TIMEOUT_MS:undefined);}

const server = http.createServer((req,res)=>{
  // Exact only: do not turn the dashboard into a generic unauthenticated gateway proxy.
  // Tailscale Serve owns the external tailnet-only boundary; the target stays loopback.
  if(req.method === "POST" && req.url.split("?")[0] === "/pair/exchange")proxyTo(GATEWAY_URL,req,res);
  // VPS-specific routes go directly to local API (not Mac)
  else if(req.url.startsWith("/api/system/vps-auth/"))proxyToLocal(req,res);
  else if(req.url.startsWith("/api/adaptive/"))proxyToLocal(req,res);
  else if(req.url.startsWith("/api/uploads"))proxyToLocal(req,res);
  // Uploaded files (an image attached in the Arturo pane, shown in its message): the API serves them with
  // nosniff and forces active content to download. Read-only methods only.
  else if(req.url.startsWith("/uploads/") && (req.method === "GET" || req.method === "HEAD"))proxyToLocal(req,res);
  else if(req.url.startsWith("/api/"))proxyToLocal(req,res);
  else serveStatic(req,res);
});


const { execFile: execFileAsync } = require("child_process");

// Async history capture
function sendHistory(ws, sess, mach) {
  const cb = (err, stdout) => {
    if (err || !stdout || !stdout.trim()) return;
    if (ws.readyState !== 1) return;
    const lines = stdout.trim().split("\n").length;
    ws.send("\x1b[33m[History: " + lines + " lines]\x1b[0m\r\n");
    ws.send(stdout.replace(/\n/g, "\r\n"));
    ws.send("\r\n\x1b[33m[Live]\x1b[0m\r\n\r\n");
  };
  if (mach === "mac") {
    execFileAsync("ssh", ["-o","ConnectTimeout=5","-o","StrictHostKeyChecking=no","-o","IdentitiesOnly=yes","-i",process.env.HOME+"/.ssh/id_ed25519",MAC_SSH_TARGET,"tmux capture-pane -t "+sess+" -p -S -500 2>/dev/null || true"], {encoding:"utf-8",timeout:10000}, cb);
  } else {
    execFileAsync("tmux", ["capture-pane","-t",sess,"-p","-S","-500"], {encoding:"utf-8",timeout:5000}, cb);
  }
}

// Set aggressive-resize on a tmux session (async, fire-and-forget)
function setAggressiveResize(sess, mach) {
  if (mach === "mac") {
    execFileAsync("ssh", ["-o","ConnectTimeout=3","-o","StrictHostKeyChecking=no","-o","IdentitiesOnly=yes","-i",process.env.HOME+"/.ssh/id_ed25519",MAC_SSH_TARGET,"tmux set-option -t "+sess+" aggressive-resize on 2>/dev/null || true"], {timeout:8000}, ()=>{});
  } else {
    execFileAsync("tmux", ["set-option","-t",sess,"aggressive-resize","on"], {timeout:3000}, ()=>{});
  }
}

// B3 voice bridge: forward any /api/* WS upgrade (e.g. /api/voice/live) to the
// local API on :8888. prependListener runs before the terminal WSS's own
// 'upgrade' handler below, so this must scope itself to /api/* and fall
// through (return without handling) for everything else, incl. /ws/terminal.
server.prependListener("upgrade", (req, socket, head) => {
  if (!req.url.startsWith("/api/")) return; // fall through to /ws/terminal etc.
  if (!wsAllowed(req)) { socket.write("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"); socket.destroy(); return; }
  const p = http.request({ hostname: API_HOST, port: API_PORT, path: req.url, method: "GET", headers: req.headers });
  p.on("upgrade", (r, s, h) => { socket.write("HTTP/1.1 101 Switching Protocols\r\n" + Object.entries(r.headers).map(([k, v]) => k + ": " + v).join("\r\n") + "\r\n\r\n"); if (h.length) socket.write(h); s.pipe(socket); socket.pipe(s); });
  // A refused upgrade (401/403/502) comes back as a plain response: pass it on, never leave the socket hanging.
  p.on("response", (r) => {
    socket.write("HTTP/1.1 " + r.statusCode + " " + (r.statusMessage || "") + "\r\nConnection: close\r\n\r\n");
    r.pipe(socket);
    r.on("end", () => socket.destroy());
  });
  p.on("error", () => socket.destroy());
  p.end();
});

// WebSocket terminal with ws library + node-pty
// A WebSocket here is a shell into a seat's pane, and browsers do not apply the same-origin
// policy to WebSockets, so every handshake must pass the origin check (dashboard-ws-origin.js).
function wsAllowed(req) {
  const d = wsOriginDecision({
    origin: req.headers.origin,
    hostHeader: req.headers.host,
    forwardedHost: req.headers["x-forwarded-host"],
    peerAddress: req.socket && req.socket.remoteAddress,
    port: PORT,
    dashboardHost: process.env.ORCHESTRA_DASHBOARD_HOST || "127.0.0.1",
    extraHosts: process.env.ORCHESTRA_DASHBOARD_ALLOWED_HOSTS || "",
  });
  if (!d.allow) console.warn("[ws] refused " + req.url.split("?")[0] + " from origin " + req.headers.origin + " (" + d.reason + ")");
  return d.allow;
}
function cookie(req, name) {
  const m = (req.headers.cookie || "").match(new RegExp("(?:^|;)\\s*" + name + "=([^;]+)"));
  return m ? decodeURIComponent(m[1]) : null;
}
function sessionSecret() {
  if (process.env.SESSION_SECRET) return process.env.SESSION_SECRET;
  try { return fs.readFileSync(path.join(process.env.ORCHESTRA_DIR || "", "state", "session-secret"), "utf8").trim() || null; }
  catch { return null; }
}
// The operator as Tailscale Serve names them (api/src/lib/tailscale-identity.ts has the full rationale):
// a loopback peer (Serve -> here) whose Tailscale-User-Login is on the allowlist. No allowlist = nobody.
function tailscaleOperator(req) {
  const peer = req.socket && req.socket.remoteAddress;
  if (!["127.0.0.1", "::1", "::ffff:127.0.0.1"].includes(peer)) return false;
  let raw = process.env.ORCHESTRA_TAILSCALE_USERS || "";
  if (!raw) { try { raw = fs.readFileSync(path.join(process.env.ORCHESTRA_DIR || "", "state", "tailscale-users"), "utf8"); } catch { raw = ""; } }
  // `login [role]` per line (Settings phase 1): only a word with an @ is a login (dashboard-tailscale-users.js).
  const allowed = allowedLogins(raw);
  const login = String(req.headers["tailscale-user-login"] || "").trim().toLowerCase();
  return !!login && allowed.includes(login);
}
// The front login proxy (combo-proxy, 2026-11-14) vouches for a tailnet caller with a shared secret header from a
// loopback peer: dashboard-proxy-vouch.js (byte-exact, timing-safe, never throws; test_dashboard_proxy_vouch.py).
function terminalSessionAllowed(req) {
  if (tailscaleOperator(req)) return true;
  if (comboProxyVouched(req)) return true;
  const token = cookie(req, "orchestra_session");
  const secret = sessionSecret();
  if (!token || !secret) return false;
  const dot = token.indexOf(".");
  if (dot < 1) return false;
  const body = token.slice(0, dot), sig = token.slice(dot + 1);
  const expected = crypto.createHmac("sha256", secret).update(body).digest("base64url");
  if (!safeEqual(sig, expected)) return false;   // bytes, never a throw: a crafted cookie must not crash the proxy
  try { const p = JSON.parse(Buffer.from(body, "base64url").toString()); return typeof p.exp === "number" && p.exp >= Date.now(); }
  catch { return false; }
}
function registeredTerminalSession(session) {
  if (!/^[A-Za-z0-9_-]{1,80}$/.test(session || "")) return false;
  try {
    const reg = JSON.parse(fs.readFileSync(path.join(process.env.ORCHESTRA_DIR || "", "registry.json"), "utf8"));
    if (Object.values(reg.agents || {}).some((a) => a && (a.tmux_session === session || a.name === session))) return true;
  } catch { /* no registry: only a listed login shell can pass */ }
  // A login shell the API started for Connect has no registry row; the API lists it while it lives (dashboard-login-shells.js).
  return listedLoginShell(session, process.env.ORCHESTRA_DIR);
}

// Dev-terminal keepalive (~20s): dashboard-terminal-keepalive.js, one timer per socket across reincarnations.
const TERMINAL_PING_MS = Number(process.env.ORCHESTRA_TERMINAL_PING_MS || 20000);
function writeTerminalInput(ws, term, m) {
  const s = m.toString();
  let c = null;
  if (typeof s === "string" && s.startsWith("{")) {
    try { c = JSON.parse(s); } catch { c = null; }
  }
  if (c && c.type === "ping") {
    if (ws.readyState === 1) { try { ws.send(JSON.stringify({ type: "pong" })); } catch { /* closing */ } }
    return;
  }
  if (c && c.type === "pong") return;
  if (c && c.type === "resize" && c.cols && c.rows) { try { term.resize(c.cols, c.rows); } catch { /* gone */ } return; }
  term.write(s);
}

// noServer + our own dispatch: with `server`, ws answers EVERY other upgrade path with 400, which killed the
// /api/voice/live upgrade the listener above had already started forwarding ("voice bridge connection error").
const wss = new WebSocketServer({ noServer: true, path: "/ws/terminal", verifyClient: (info) => {
  if (!wsAllowed(info.req)) return false;
  if (!terminalSessionAllowed(info.req)) { console.warn("[ws] refused /ws/terminal: authenticated session required"); return false; }
  if (!registeredTerminalSession(new URL(info.req.url, "http://localhost").searchParams.get("session"))) { console.warn("[ws] refused /ws/terminal: registered session required"); return false; }
  return true;
} });
server.on("upgrade", (req, socket, head) => {
  if (req.url.startsWith("/api/")) return; // the /api/* forwarder above owns it
  if (req.url.split("?")[0] !== "/ws/terminal") { socket.write("HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n"); socket.destroy(); return; }
  wss.handleUpgrade(req, socket, head, (ws) => wss.emit("connection", ws, req));
});
wss.on("connection", (ws, req) => {
  const url = new URL(req.url, "http://localhost");
  const session = url.searchParams.get("session");
  const machine = url.searchParams.get("machine") || "local";
  const initCols = parseInt(url.searchParams.get("cols")) || 80;
  const initRows = parseInt(url.searchParams.get("rows")) || 24;
  if (!session) { ws.send("\r\n\x1b[31mError: session required\x1b[0m\r\n"); ws.close(); return; }
  console.log("[ws-terminal] " + machine + ":" + session);
  sendHistory(ws, session, machine);
  // Do not set aggressive-resize here: the server's window-size is "latest", so this
  // client's resize is what the window uses. Forcing aggressive-resize shrinks the
  // shared seat to the smallest attached viewer and fights "latest".

  if (!pty) { ws.send("\r\n\x1b[33m[Web terminal unavailable: node-pty is not installed on this host]\x1b[0m\r\n"); ws.close(); return; }
  let shell, args;
  if (machine === "mac") {
    shell = "ssh"; args = ["-o","ConnectTimeout=5","-o","StrictHostKeyChecking=no","-o","IdentitiesOnly=yes","-i",process.env.HOME+"/.ssh/id_ed25519","-t",MAC_SSH_TARGET,"tmux attach -t "+session];
  } else {
    shell = "tmux"; args = ["attach","-t",session];
  }
  const ptyEnv = { ...process.env, TERM: "xterm-256color" };
  delete ptyEnv.TMUX;
  delete ptyEnv.TMUX_PANE;
  const term = pty.spawn(shell, args, { name:"xterm-256color", cols:initCols, rows:initRows, cwd:process.env.HOME, env:ptyEnv });
  console.log("[ws-terminal] pid=" + term.pid);
  term.onData(d => { if(ws.readyState===1) ws.send(d); });
  attachTerminalKeepalive(ws, TERMINAL_PING_MS);
  ws.on("message", m => writeTerminalInput(ws, term, m));
  const cleanup = () => { try{term.kill();}catch{} };
  ws.on("close", cleanup); ws.on("error", cleanup);
  term.onExit(({exitCode}) => {
    console.log("[ws-terminal] exit "+session+" code="+exitCode);
    if(ws.readyState===1){
      // Check if reincarnation is pending (handoff file exists and is fresh)
      const handoffPath = require("path").join(__dirname, "state", "handoffs", session + ".json");
      let reincarnating = false;
      try {
        const stat = require("fs").statSync(handoffPath);
        reincarnating = (Date.now() - stat.mtimeMs) < 300000; // < 5 min old
      } catch {}

      if (reincarnating) {
        ws.send("\r\n\x1b[33m\x1b[1m⟳ Context full. Reincarnating...\x1b[0m\r\n");
        ws.send("\x1b[90mYour agent is transferring its memory to a new instance.\x1b[0m\r\n");
        ws.send("\x1b[90mThis takes about 10 seconds. Your work is preserved.\x1b[0m\r\n");
        // Keep WS open — auto-reconnect will happen when new tmux session appears
        setTimeout(() => {
          // Try to reattach to the new session
          try {
            const newTerm = pty.spawn("tmux", ["attach", "-t", session], {
              name: "xterm-256color", cols: initCols, rows: initRows,
              cwd: process.env.HOME, env: {...process.env, TERM: "xterm-256color"},
            });
            ws.send("\r\n\x1b[32m\x1b[1m✓ Reincarnated. Continuing...\x1b[0m\r\n\r\n");
            newTerm.onData(d => { if(ws.readyState===1) ws.send(d); });
            ws.removeAllListeners("message");
            ws.on("message", m => writeTerminalInput(ws, newTerm, m));
            const newCleanup = () => { try{newTerm.kill();}catch{} };
            ws.removeAllListeners("close"); ws.removeAllListeners("error");
            attachTerminalKeepalive(ws, TERMINAL_PING_MS);
            ws.on("close", newCleanup); ws.on("error", newCleanup);
            newTerm.onExit(() => { if(ws.readyState===1){ws.send("\r\n\x1b[33m[Session ended]\x1b[0m\r\n");ws.close();} });
          } catch(e) {
            ws.send("\r\n\x1b[31mReincarnation failed: "+e.message+"\x1b[0m\r\n");
            ws.close();
          }
        }, 12000); // Wait 12s for spawn to complete
      } else {
        ws.send("\r\n\x1b[33m[Session ended]\x1b[0m\r\n");
        ws.close();
      }
    }
  });
});

// Idle keep-alive must outlive the proxy in front of us. Node closes an idle connection after 5s
// by default; Tailscale Serve (and most reverse proxies) keep theirs far longer, so the first
// request after a pause went out on a connection we had already closed. A GET is retried by the
// front proxy; a POST is not, and came back 502 with an empty body — every Arturo message sent
// after >5s of quiet (found on staging, 2026-09-30). headersTimeout must exceed keepAliveTimeout.
server.keepAliveTimeout = Number(process.env.ORCHESTRA_KEEPALIVE_MS || 120000);
server.headersTimeout = server.keepAliveTimeout + 5000;
server.listen(PORT, process.env.ORCHESTRA_DASHBOARD_HOST || "127.0.0.1", () => console.log("Dashboard proxy on :" + PORT + " (ws+pty)"));
