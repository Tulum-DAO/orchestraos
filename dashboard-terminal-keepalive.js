// dashboard-terminal-keepalive.js: the dev terminal's keepalive (~20 s). The browser cannot send protocol pings, so a
// JSON {type:"ping"} data frame goes too (dashboard-proxy.js answers the browser's own pings; neither reaches the pty).
//
// ONE timer per socket. The timer lives on the socket, and attaching again (the pane behind it was reincarnated, and
// its close/error listeners went with the old pty) clears the old one first and re-registers the stop. Before this,
// every reincarnation left a timer waking every 20 s forever, also after the socket closed (codex-gm, PR #721).
// test_dashboard_terminal_keepalive.py counts the live timers.
"use strict";
const KEEPALIVE = Symbol("terminalKeepalive");

function attachTerminalKeepalive(ws, ms) {
  if (ws[KEEPALIVE]) ws[KEEPALIVE]();
  const timer = setInterval(() => {
    if (ws.readyState === 1) {
      try { ws.ping(); } catch { /* closing */ }
      try { ws.send(JSON.stringify({ type: "ping" })); } catch { /* closing */ }
    }
  }, ms);
  if (timer.unref) timer.unref();
  const stop = () => {
    clearInterval(timer);
    if (ws[KEEPALIVE] === stop) ws[KEEPALIVE] = null;
    ws.removeListener("close", stop);
    ws.removeListener("error", stop);
  };
  ws[KEEPALIVE] = stop;
  ws.on("close", stop);
  ws.on("error", stop);
}

module.exports = { attachTerminalKeepalive };
