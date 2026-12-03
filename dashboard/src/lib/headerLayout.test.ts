/**
 * The header bell sits IN its row, and the chat transcript scrolls back through its history.
 * Shaw, 2026-10-11: on the agent page the bell (#400) sat ~16px below the moon / siren / brain
 * icons, and in Chat mode (the agent page and the Agents-page panel) a long transcript could not
 * be scrolled up at all. Both were layout, so the rule is pinned at the source like features.test.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { bellHost } from './bellPlacement.ts';
import { isFollowing } from './threadKit/anchor.ts';

const src = (p: string) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8');

// ---- the bell -------------------------------------------------------------------------------

test('bellHost: desktop uses a page header slot when one is mounted, else the corner', () => {
  assert.equal(bellHost({ desktop: true, pageSlot: true, phoneSlot: true }), 'page');
  assert.equal(bellHost({ desktop: true, pageSlot: false, phoneSlot: true }), 'corner');
});

test('bellHost: on an agent page a phone uses the page header (one bar, not two stacked)', () => {
  assert.equal(bellHost({ desktop: false, pageSlot: true, phoneSlot: true, chatRoute: true }), 'page');
  assert.equal(bellHost({ desktop: false, pageSlot: false, phoneSlot: true, chatRoute: true }), 'phone');
});

test('the phone bar is hidden on agent pages, sits above page headers, and the layout uses the visible height', () => {
  const layout = src('layouts/DashboardLayout.tsx');
  assert.match(layout, /isChatRoute \? 'hidden' : 'flex'/);
  assert.match(layout, /z-\[25\]/);
  assert.match(layout, /\bh-dvh\b/);
  const top = src('components/agent/TopBar.tsx');
  assert.doesNotMatch(top, /ArturoButton|Brain|Siren|cycleTheme/, 'the agent bar is menu, seat, Chat/Dev and the bell');
  assert.match(layout, /showArturoPill\(\) && <FloatingArturo \/>/, 'Arturo floats, behind the feature flag');
  assert.match(layout, /top: 'var\(--vv-top, 0px\)', height: 'var\(--vvh, 100dvh\)'/, 'the app is pinned to the visible area, so the keyboard never covers the CLI');
  // #414 undid Safari's pan for every field and Dev mode's CLI line went under the keyboard.
  // Measured on a phone, the pan is a 278px WINDOW scroll reported ~500 ms late (a viewport
  // readout), the cause of the chat-mode "fly up"; it is undone for chat fields only, and Dev mode keeps the
  // browser's own behaviour (data-keyboard-native).
  assert.match(layout, /closest\?\.\('\[data-keyboard-native\]'\)\) return;\s*window\.scrollTo\(0, 0\)/,
    'a scroll undo never touches Dev mode');
  assert.match(src('pages/AgentPage.tsx'), /data-keyboard-native className="flex-1 min-h-0 bg-black/, 'the Dev terminal opts out');
  assert.match(src('components/AgentCard.tsx'), /data-keyboard-native=\{devMode \? '' : undefined\}/, 'the Dev panel opts out');
  assert.equal((src('pages/AgentPage.tsx').match(/data-arturo-avoid/g) ?? []).length, 2, 'composer and Dev key bar are marked');
  assert.match(src('pages/AgentPage.tsx'), /OPEN_SIDEBAR_EVENT/, 'the agent menu button opens the one sidebar');
  assert.doesNotMatch(top, /data-header-end-slot className="hidden/, 'the bell slot shows on phones too');
  assert.doesNotMatch(src('pages/Agents.tsx'), /"sticky top-0 z-20/, 'the Agents header no longer sticks under the phone bar');
});

test('bellHost: a phone off an agent page uses the phone bar', () => {
  assert.equal(bellHost({ desktop: false, pageSlot: true, phoneSlot: true }), 'phone');
  assert.equal(bellHost({ desktop: false, pageSlot: false, phoneSlot: true }), 'phone');
  assert.equal(bellHost({ desktop: false, pageSlot: false, phoneSlot: false }), 'corner');
});

test('the layout portals its ONE bell into the header slot instead of guessing the row height', () => {
  const layout = src('layouts/DashboardLayout.tsx');
  assert.equal((layout.match(/<NotificationBell\b/g) ?? []).length, 1, 'still one bell mount');
  assert.match(layout, /createPortal\(bell, pageBellSlot\)/);
  assert.match(layout, /createPortal\(bell, phoneBellSlot\)/);
  assert.match(layout, /<HeaderEndSlotContext\.Provider value=\{setPageBellSlot\}>/);
  assert.match(layout, /ref=\{setPhoneBellSlot\}/);
  // The phone bar no longer reserves blank room for a floating bell.
  assert.doesNotMatch(layout, /ml-auto mr-12/);
});

test('the agent top bar ends with the slot then the gear, inside the icon row, and reserves no padding for a fixed bell', () => {
  const topbar = src('components/agent/TopBar.tsx');
  assert.match(topbar, /useContext\(HeaderEndSlotContext\)/);
  // The bell's slot, then only the gear (the agent's panel, beside the bell as on Arturo's page), then the row ends.
  assert.match(topbar, /<div ref=\{registerEndSlot \?\? undefined\} data-header-end-slot className="flex items-center" \/>\s*\{\/\*[^*]*\*\/\}\s*\{onSettings && seat && \([\s\S]*?<Settings size=\{20\} \/>\s*<\/button>\s*\)\}\s*<\/div>\s*<\/div>\s*\);/,
    'the slot is followed only by the gear, the last child of the controls row');
  assert.doesNotMatch(topbar, /md:pr-12/);
});

test('the bell is a 40px flex box like its neighbours, and its badge takes no layout space', () => {
  const bell = src('components/NotificationBell.tsx');
  assert.match(bell, /className="relative flex shrink-0 items-center" ref=\{dropdownRef\}/);
  assert.match(bell, /className="relative flex items-center justify-center p-2 text-foreground/);
  assert.match(bell, /<Bell size=\{24\} \/>/);
  assert.match(bell, /<span className="pointer-events-none absolute -top-0\.5 -right-0\.5 /);
});

test('the notifications panel and its sign-in modal are portalled to the page, above the floating agent pane', () => {
  // Inside the top bar (its own stacking context) the panel sat behind the floating agent pane, whatever its z.
  const bell = src('components/NotificationBell.tsx');
  assert.match(bell, /import \{ createPortal \} from 'react-dom'/);
  assert.match(bell, /dropdownOpen && at && createPortal\(/, 'the panel renders at the page level');
  assert.match(bell, /authOpen && createPortal\(/, 'and so does the sign-in modal it opens');
  assert.equal((bell.match(/document\.body,/g) ?? []).length, 2);
  assert.match(bell, /className="fixed w-72 [^"]*z-\[80\]"/, 'fixed under the bell, above the pane');
  assert.match(bell, /!panelRef\.current\?\.contains\(t\)/, 'a click inside the portalled panel does not close it');
  assert.doesNotMatch(bell, /absolute right-0 top-full mt-2 w-72/, 'no longer drawn inside the bar');
  // the stack it has to clear: floating agent card 50/60/70, Arturo's pane 76
  const z80 = 80;
  for (const n of [...src('components/AgentCard.tsx').matchAll(/z-\[(\d+)\]/g)].map((m) => Number(m[1]))) assert.ok(n < z80);
  assert.match(src('components/arturo/arturo.css'), /z-index:76;/);
});

// ---- the chat transcript --------------------------------------------------------------------

test('the transcript scroller does not bottom-anchor with justify-end (overflow would go off the top)', () => {
  const view = src('components/chat/TranscriptChatView.tsx');
  const scroller = view.match(/: '(flex-1 overflow-y-auto min-h-0[^']*)'/);
  assert.ok(scroller, 'non-compact scroller class found');
  assert.doesNotMatch(scroller[1], /justify-end|flex-col-reverse/, scroller[1]);
  assert.match(scroller[1], /overflow-y-auto/);
  assert.match(scroller[1], /min-h-0/);
  // ...the column bottom-anchors itself with an auto margin instead.
  assert.match(view, /"mt-auto w-full max-w-\[calc\(860px\+var\(--ui-col-extra,0px\)\)\] mx-auto px-4 pt-4 ui-feed-gap"/);
});

test('the transcript follows the tail only while the reader is at the bottom, and otherwise holds them still', () => {
  const view = src('components/chat/TranscriptChatView.tsx');
  // the shared thread scroller (lib/useStickToBottom.ts), its rows the column's children
  assert.match(view, /useStickToBottom\(scrollRef, \{ rows: columnRef \}\)/);
  // (r70: the scroll handler also marks the newest reply seen at the bottom, lib/threadKit/catchUp.ts)
  assert.match(view, /onScroll=\{onThreadScroll\}/);
  assert.match(view, /const onThreadScroll = useCallback\(\(\) => \{ stick\.onScroll\(\); markSeen\(\); \}/);
  assert.match(view, /<div ref=\{columnRef\}/);
  // the rule itself: only the bottom (rounding aside) follows; a reader up a line or more is left alone
  assert.equal(isFollowing({ scrollTop: 1000, scrollHeight: 2000, clientHeight: 1000 }), true);
  assert.equal(isFollowing({ scrollTop: 981, scrollHeight: 2000, clientHeight: 1000 }), false);
  assert.equal(isFollowing({ scrollTop: 0, scrollHeight: 2000, clientHeight: 1000 }), false);
});

test('Chat mode never mounts the Dev terminal, whose document wheel/touch hack would eat the scroll', () => {
  // WebTerminal captures wheel and touchmove on the DOCUMENT (tmux copy-mode scroll) and only
  // ignores events outside its container; it must not exist at all while Chat mode is showing.
  const cases: [string, RegExp, string][] = [
    // The page's body is the terminal only for the seat itself in Dev (lib/subagentView.ts pageBody): a subagent's
    // read-only transcript never mounts it either.
    ['pages/AgentPage.tsx', /body === 'terminal' \? \(/, '<Feed agentId'],
    ['components/AgentCard.tsx', /devMode \? \(/, '<TranscriptChatView'],
  ];
  for (const [file, devBranch, chatView] of cases) {
    const s = src(file);
    const dev = s.search(devBranch);
    const elseAt = s.indexOf(') : (', dev);
    const chat = s.indexOf(chatView, elseAt);
    assert.ok(dev > 0 && elseAt > dev && chat > elseAt, file);
    const chatBranch = s.slice(elseAt, s.indexOf('\n            )}', chat) > 0 ? s.indexOf('\n            )}', chat) : chat + 2000);
    assert.doesNotMatch(chatBranch, /<WebTerminal/, `${file}: no terminal in the chat branch`);
  }
  assert.match(src('components/WebTerminal.tsx'), /if \(!container\.contains\(e\.target as Node\)\) return;\s*e\.preventDefault\(\);/);
});

test('the Connect sheet is content height: capped, never a fixed tall box or a pinned terminal', () => {
  // "a bit too tall". It was h-[94vh] whatever it held, plus a 62vh terminal block.
  const modal = src('components/agent/ProviderConnectModal.tsx');
  assert.match(modal, /max-h-\[min\(85dvh,560px\)\] flex flex-col overflow-hidden/);
  assert.match(modal, /min-h-0 overflow-y-auto/);
  assert.doesNotMatch(modal, /h-\[94vh\]|h-\[min\(62vh/);
  assert.doesNotMatch(modal, /sticky bottom-0/);
});
