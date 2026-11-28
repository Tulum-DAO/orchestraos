import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { fingerprint, attachCachedMenu, needsMenuRefresh, menuCountFor, menuRead } from "./status-stream.js";

// The chat view's "The agent is asking" card is the event's pending_menu. An event goes out only when the
// fingerprint changes, and the client keeps its last pending_menu whenever an event omits the field.
const q = (question: string) => ({ kind: "options", question, options: [{ n: "1", label: "A" }, { n: "2", label: "B" }] });
const ev = (pending_menu?: unknown) => ({ seat: "s", status: "waiting_permission", ts: 0, activity: "", tool: "",
  has_pending_menu: true, ...(pending_menu === undefined ? {} : { pending_menu }) });
const st = (has = false) => ({ session: "s", state: "waiting_permission", has_pending_menu: has }) as never;

describe("status stream menu events", () => {
  it("a new question replacing the answered one changes the fingerprint, so it is sent", () => {
    assert.notEqual(fingerprint(ev(q("Q1"))), fingerprint(ev(q("Q2"))));
  });
  it("the same question re-read is not a change", () => {
    assert.equal(fingerprint(ev(q("Q1"))), fingerprint(ev(q("Q1"))));
  });
  it("new options under the same question are a change", () => {
    const a = q("Q1"); const b = { ...q("Q1"), options: [{ n: "1", label: "C" }] };
    assert.notEqual(fingerprint(ev(a)), fingerprint(ev(b)));
  });
  it("a computed screen with no menu sends pending_menu null, so the client drops the old question", () => {
    const e = { seat: "s", status: "working", ts: 0 } as Record<string, unknown>;
    attachCachedMenu(e as never, st(false), undefined, { at: 0, computed: true, has: false, menu: null });
    assert.equal(e.has_pending_menu, false);
    assert.ok(Object.prototype.hasOwnProperty.call(e, "pending_menu"));
    assert.equal(e.pending_menu, null);
  });
  it("a computed menu is attached as is", () => {
    const e = { seat: "s", status: "waiting_permission", ts: 0 } as Record<string, unknown>;
    attachCachedMenu(e as never, st(true), undefined, { at: 0, computed: true, has: true, menu: q("Q2") });
    assert.equal(e.has_pending_menu, true);
    assert.deepEqual(e.pending_menu, q("Q2"));
  });
  it("no computation yet still omits the field (the client keeps its last good value)", () => {
    const e = { seat: "s", status: "working", ts: 0 } as Record<string, unknown>;
    attachCachedMenu(e as never, st(false), undefined, undefined);
    assert.ok(!Object.prototype.hasOwnProperty.call(e, "pending_menu"));
  });
});

describe("menu refresh timing and event volume", () => {
  it("a status change re-reads the menu even when the cached copy is fresh (answered -> working)", () => {
    assert.equal(needsMenuRefresh({ flagged: false, statusChanged: true, hadMenu: true, stale: false }), true);
  });
  it("a fresh cache with no status change is not re-read", () => {
    assert.equal(needsMenuRefresh({ flagged: true, statusChanged: false, hadMenu: true, stale: false }), false);
  });
  it("a stale flagged seat is re-read; an unflagged quiet seat is not", () => {
    assert.equal(needsMenuRefresh({ flagged: true, statusChanged: false, hadMenu: false, stale: true }), true);
    assert.equal(needsMenuRefresh({ flagged: false, statusChanged: false, hadMenu: false, stale: true }), false);
  });
  it("cursor moves and capture times do not change the fingerprint (no event churn)", () => {
    const a = { ...q("Q1"), selected_n: "1", captured_at: 1, options: [{ n: "1", label: "A", checked: false }] };
    const b = { ...q("Q1"), selected_n: "2", captured_at: 2, options: [{ n: "1", label: "A", checked: true }] };
    assert.equal(fingerprint(ev(a)), fingerprint(ev(b)));
  });
  it("a menu whose options are not a list never throws", () => {
    assert.doesNotThrow(() => fingerprint(ev({ question: "Q1", options: "garbled" })));
  });
});

// Tonight (2026-11-23 ~15:16 ET) orchestraos-builder's rate-limit dialog closed. The gateway's next rows carried no
// has_pending_menu (its "no": the same detector sweep that reads /agent-screen), the screen re-read missed, and the
// stream kept sending the answered dialog: a dead card in the chat and "Needs you 1" on the rail.
const rateLimit = { kind: "options", question: "What do you want to do?", options: [
  { n: "1", label: "Stop and wait for limit to reset" }, { n: "2", label: "Wait here and continue" },
  { n: "3", label: "Your organization's usage credit cap is reached for this period." }] };
const gw = (has: boolean) => ({ session: "s", state: has ? "waiting_permission" : "idle", source: "gateway",
  ...(has ? { has_pending_menu: true } : {}) }) as never;
type Ev = Record<string, unknown>;
const tick = (st: unknown, prev: Ev | undefined, cached: unknown, now: number): Ev => {
  const e: Ev = { seat: "s", status: "idle", ts: 0 };
  attachCachedMenu(e as never, st as never, prev as never, cached as never, now);
  e.needs_you = { menus: menuCountFor(e as never, prev as never) };
  return e;
};

describe("the gateway's no is trusted like its yes", () => {
  it("tonight's sequence clears: menu, then gateway no, then no fresh read", () => {
    const read = menuRead(1_000, rateLimit, true);
    const t1 = tick(gw(true), undefined, read, 1_000);
    assert.deepEqual(t1.pending_menu, rateLimit);
    assert.equal((t1.needs_you as { menus: number }).menus, 1);
    const t2 = tick(gw(false), t1, read, 2_000);          // gateway says no; the re-read missed (cache unchanged)
    assert.equal(t2.has_pending_menu, false);
    assert.ok(Object.prototype.hasOwnProperty.call(t2, "pending_menu"));
    assert.equal(t2.pending_menu, null);
    assert.equal((t2.needs_you as { menus: number }).menus, 0);
    const t3 = tick(gw(false), t2, read, 12_000);         // still no, still no fresh read
    assert.equal(t3.has_pending_menu, false);
    assert.equal(t3.pending_menu, null);
    assert.equal((t3.needs_you as { menus: number }).menus, 0);
  });
  it("with no screen read at all, the last event's menu is not carried over a gateway no", () => {
    const prev = { seat: "s", status: "waiting_permission", ts: 0, has_pending_menu: true, pending_menu: rateLimit,
      needs_you: { menus: 1 } };
    const e = tick(gw(false), prev, undefined, 5_000);
    assert.equal(e.has_pending_menu, false);
    assert.equal(e.pending_menu, null);
    assert.equal((e.needs_you as { menus: number }).menus, 0);
  });
  it("a missing or stale read keeps the menu while the gateway still says yes", () => {
    const read = menuRead(0, rateLimit, true);
    const e = tick(gw(true), undefined, read, 60_000);
    assert.equal(e.has_pending_menu, true);
    assert.deepEqual(e.pending_menu, rateLimit);
    const prev = { seat: "s", status: "waiting_permission", ts: 0, has_pending_menu: true, needs_you: { menus: 1 } };
    const f = tick(gw(true), prev, undefined, 60_000);
    assert.equal(f.has_pending_menu, true);
    assert.equal((f.needs_you as { menus: number }).menus, 1);
  });
  it("a fresh read taken under the gateway's no still shows a menu that appeared after its sweep", () => {
    const read = menuRead(1_000, rateLimit, false);
    const e = tick(gw(false), undefined, read, 2_000);
    assert.equal(e.has_pending_menu, true);
    assert.deepEqual(e.pending_menu, rateLimit);
  });
  it("a stale read taken under a no is dropped", () => {
    const read = menuRead(0, rateLimit, false);
    const e = tick(gw(false), undefined, read, 60_000);
    assert.equal(e.has_pending_menu, false);
    assert.equal(e.pending_menu, null);
  });
  it("a row that is not the gateway's (no answer either way) still carries the last value", () => {
    const prev = { seat: "s", status: "waiting_permission", ts: 0, has_pending_menu: true, pending_menu: rateLimit };
    const e: Ev = { seat: "s", status: "idle", ts: 0 };
    attachCachedMenu(e as never, st(false), prev as never, undefined, 5_000);
    assert.equal(e.has_pending_menu, true);
    assert.deepEqual(e.pending_menu, rateLimit);
  });
  it("a read under the gateway's no that found nothing is a computed no menu", () => {
    const e = tick(gw(false), undefined, menuRead(1_000, null, false), 2_000);
    assert.equal(e.has_pending_menu, false);
    assert.equal(e.pending_menu, null);
  });
  it("the menu count is the event's own flag once it has one; only an unanswered event carries the last count", () => {
    const prev = { seat: "s", status: "waiting_permission", ts: 0, needs_you: { menus: 1 } } as never;
    assert.equal(menuCountFor({ seat: "s", status: "idle", ts: 0, has_pending_menu: false } as never, prev), 0);
    assert.equal(menuCountFor({ seat: "s", status: "idle", ts: 0, has_pending_menu: true } as never, undefined), 1);
    assert.equal(menuCountFor({ seat: "s", status: "idle", ts: 0 } as never, prev), 1);
    assert.equal(menuCountFor({ seat: "s", status: "idle", ts: 0 } as never, undefined), 0);
  });
});
