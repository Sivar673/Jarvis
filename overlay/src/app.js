// The overlay's renderer. It holds no state and makes no decisions.
//
// Everything on screen came from a broker event. There is no local model of
// what is allowed, no cached approval, no tier logic. If any of that starts
// accumulating here, the overlay has become a place where the meaning of an
// approval can differ from the broker's — and the broker is the only thing
// that actually enforces anything.
//
// ## The one rule this file must never break
//
// **Nothing from an event is ever inserted as markup.** Every value goes in
// through `textContent` or `setAttribute`, never `innerHTML`. Tool arguments
// are model-influenced by nature — `mail.send(to=…)` has to display whatever
// the model asked for, because that *is* the action being approved — so the
// only thing standing between an argument value and a forged dialog is that
// values cannot escape their slot.
//
// A test greps this file for `innerHTML` and fails if it appears. That is a
// blunt check and it is the right one: this is a rule about a whole file, and
// a reviewer will not notice the one line that breaks it.

import { ArcCore } from "./arccore.js";

const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const els = {
  root: document.getElementById("overlay"),
  status: document.getElementById("status"),
  transcript: document.getElementById("transcript"),
  activity: document.getElementById("activity"),
  approval: document.getElementById("approval"),
  cost: document.getElementById("cost"),
};

let currentTurn = null;
let dismissTimer = null;
let pendingApproval = null;
let approveArmedAt = 0;

// A click is as cheap as saying "yes". The overlay appears over whatever you
// were working in, and it can appear *under your cursor* mid-click — so an
// approval could be granted by a click that was aimed at something else
// entirely. The voice channel answers this with a spoken token you cannot
// produce by accident; the pointer equivalent is time.
//
// The Approve button is inert for this long after the prompt renders. Clicks
// before then are ignored and do not restart the timer, so this delays an
// approval by a third of a second and cannot be used to block one.
const ARM_DELAY_MS = 350;

// -- rendering helpers ---------------------------------------------------

/** Build an element with text content. Never parses markup.
 *
 * Every string that came off an event goes through `visibleText` on the way
 * in, so a non-printing character cannot occupy a slot it does not appear to
 * occupy. See display.js — and note this is the *only* place text enters the
 * DOM, so applying it here is what makes "always" true. */
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = visibleText(text);
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

/** Render tool arguments as a definition list of plain text.
 *
 * Nothing is hidden. Everything the broker sent is in the DOM and reachable —
 * a dialog that silently drops arguments is a dialog you cannot trust, and
 * "and 45 more" would mean approving things the user was never shown. The
 * bounding is done by making the region *scrollable* (see style.css), which
 * keeps every value reachable while keeping the buttons and the taint warning
 * on screen regardless of how many there are. */
function renderArgs(container, args) {
  clear(container);
  for (const [key, value] of Object.entries(args || {})) {
    const row = el("div", "arg");
    row.appendChild(el("span", "arg-key", key));
    // The value is model-influenced. textContent is what keeps it a value;
    // `dir` and the isolation in style.css are what keep it in its slot.
    const shown = el("span", "arg-value", value);
    shown.setAttribute("dir", "ltr");
    row.appendChild(shown);
    container.appendChild(row);
  }
}

// -- event handling ------------------------------------------------------

let core = null;

/** The ring and the status line move together or they lie to each other.
 *
 * Six states, the same six the web app and the website use, from the same
 * `arccore.js`. The overlay was the one surface still without it: it had the
 * HUD palette and the tokens but not the component they exist for, so the
 * panel showed Jarvis's state only as a word.
 *
 * `setState` is a no-op for an unknown name, so a typo here dims the ring
 * rather than throwing inside an event handler and killing the renderer.
 */
function setState(state, words) {
  if (core) core.setState(state);
  els.status.textContent = words;
}

// Exported so the geometry harness can drive the real handlers rather than
// a copy of them. app.js became a module when ArcCore arrived, and a
// module's top-level bindings are not globals: without this the harness
// would have to reimplement the rendering it exists to measure.
export const handlers = {
  wake_requested() {
    show();
    setState("LISTENING", "listening");
  },

  turn_started(event) {
    currentTurn = event.turn_id;
    pendingApproval = null;
    clear(els.activity);
    clear(els.approval);
    els.transcript.textContent = "";
    els.cost.textContent = "";
    setState("LISTENING",
             event.trigger === "hotkey" ? "listening (hotkey)" : "listening");
    show();
  },

  transcript(event) {
    if (event.final) setState("THINKING", "thinking");
    els.transcript.textContent = event.text || "";
    els.transcript.classList.toggle("partial", !event.final);
  },

  tool_call(event) {
    const row = el("div", "tool running");
    row.appendChild(el("span", "tool-name", event.tool));
    row.appendChild(el("span", "tool-tier", event.tier));
    const args = el("div", "tool-args");
    renderArgs(args, event.args);
    row.appendChild(args);
    row.dataset.tool = event.tool;
    els.activity.appendChild(row);
    setState("EXECUTING", event.tool);
  },

  tool_result(event) {
    const rows = els.activity.querySelectorAll(".tool.running");
    const row = rows[rows.length - 1];
    if (!row) return;
    row.classList.remove("running");
    row.classList.add(event.ok ? "ok" : "failed");
    row.appendChild(el("div", "tool-summary", event.summary));
  },

  // The only handler that draws an approval. Its input is a broker-built
  // prompt; there is no other event kind that can reach this code, because
  // the broker refuses to publish `approval_pending` on a client's behalf.
  approval_pending(event) {
    const prompt = event.prompt;
    pendingApproval = {
      turn_id: event.turn_id,
      args_digest: prompt.args_digest,
    };

    clear(els.approval);
    const card = el("div", "approval-card");
    card.appendChild(el("div", "approval-title", "Approve this action?"));
    card.appendChild(el("div", "approval-tool", prompt.tool));

    // The taint warning goes *above* the arguments, and outside the scroll
    // region. It used to be last, after the arguments and the reason, which
    // meant the number of arguments decided whether it was on screen — and
    // the number of arguments is attacker-influenced. "A web page may be why
    // you are being asked this" is the one line that must never need
    // scrolling to reach.
    if (prompt.taint && prompt.taint.length) {
      const warn = el("div", "approval-taint");
      warn.appendChild(
        el("div", "taint-head",
           "This turn processed content the assistant did not author."),
      );
      // Capped, matching ApprovalPrompt.render in Python. Uncapped, sixty
      // ingested sources pushed the Approve button off screen — measured, not
      // supposed; see tests/test_overlay_geometry.py.
      // The sentence above is pinned; the sources below it scroll. The whole
      // block used to be rigid, and on the real 320-point window five sources
      // and a wrapped heading came to 129px of a 140px card — which left no
      // room for the buttons and pushed Approve out of the window entirely.
      // Scrolling the list is not the same as hiding it: the head states that
      // the turn is tainted and never moves, and every source remains
      // reachable.
      const list = el("div", "taint-sources");
      for (const source of prompt.taint.slice(0, MAX_TAINT_SOURCES)) {
        list.appendChild(
          el("div", "taint-source", `${source.channel}: ${source.locator}`),
        );
      }
      if (prompt.taint.length > MAX_TAINT_SOURCES) {
        list.appendChild(
          el("div", "taint-source",
             `… and ${prompt.taint.length - MAX_TAINT_SOURCES} more`),
        );
      }
      warn.appendChild(list);
      card.appendChild(warn);
    }

    // Everything the broker sent, scrollable rather than clipped. The card
    // stops growing; the content stays reachable.
    const scroll = el("div", "approval-scroll");
    const args = el("div", "approval-args");
    renderArgs(args, prompt.args);
    scroll.appendChild(args);
    scroll.appendChild(el("div", "approval-reason", prompt.reason));
    card.appendChild(scroll);

    const buttons = el("div", "approval-buttons");
    const yes = el("button", "approve disarmed", "Approve");
    approveArmedAt = Date.now() + ARM_DELAY_MS;
    setTimeout(() => yes.classList.remove("disarmed"), ARM_DELAY_MS);
    yes.addEventListener("click", () => {
      if (!pendingApproval) return;
      if (Date.now() < approveArmedAt) return;   // see ARM_DELAY_MS
      invoke("approve", { args: pendingApproval });
      pendingApproval = null;
      clear(els.approval);
      setState("EXECUTING", "approved");
    });
    const no = el("button", "reject", "Cancel");
    no.addEventListener("click", () => {
      pendingApproval = null;
      clear(els.approval);
      setState("IDLE", "cancelled");
    });
    buttons.appendChild(yes);
    buttons.appendChild(no);
    card.appendChild(buttons);

    els.approval.appendChild(card);
    cancelDismiss();
    setState("AWAITING_APPROVAL", "waiting for you");
    show();
  },

  approval_resolved(event) {
    pendingApproval = null;
    clear(els.approval);
    setState("EXECUTING", `${event.outcome} by ${event.channel}`);
  },

  cost(event) {
    const turn = Number(event.turn_dollars || 0);
    const session = Number(event.session_dollars || 0);
    // Blank rather than "$0.00" when no pricing is configured: a cost display
    // that invents a number is worse than one that shows nothing.
    els.cost.textContent =
      turn === 0 && session === 0
        ? ""
        : `$${turn.toFixed(4)} this turn · $${session.toFixed(4)} session`;
  },

  turn_finished() {
    setState("IDLE", "done");
    scheduleDismiss(2500);
  },

  halted(event) {
    setState("KILL_SWITCH", "halted");
    clear(els.approval);
    clear(els.activity);
    els.transcript.textContent = event.reason || "All tool access revoked.";
    cancelDismiss();
  },
};

const mount = document.getElementById("core-mount");
if (mount) core = new ArcCore(mount, { size: 34, state: "IDLE" });

listen("broker-event", ({ payload }) => {
  const event = Array.isArray(payload) ? payload[0] : payload;
  const handler = handlers[event.event];
  if (handler) handler(event);
});

listen("broker-disconnected", () => {
  setState("KILL_SWITCH", "broker disconnected");
  cancelDismiss();
});

// -- visibility ----------------------------------------------------------

function show() {
  els.root.classList.remove("hidden");
  // Removing the class is not enough and never was. The Tauri window is
  // created hidden, so without this the whole renderer — including a pending
  // approval's arguments and taint warning — paints into a window that is not
  // on screen. See the `present` command in main.rs.
  invoke("present");
  cancelDismiss();
}

function scheduleDismiss(delay) {
  cancelDismiss();
  // Never auto-dismiss over a pending approval: the question would vanish
  // while the user was reading it, and the action would stay unapproved with
  // no explanation on screen.
  if (pendingApproval) return;
  dismissTimer = setTimeout(() => invoke("dismiss"), delay);
}

function cancelDismiss() {
  if (dismissTimer) {
    clearTimeout(dismissTimer);
    dismissTimer = null;
  }
}

// Focus loss dismisses after a delay rather than immediately, so clicking
// through to another window while reading does not make the overlay vanish
// mid-sentence.
window.addEventListener("blur", () => scheduleDismiss(4000));
window.addEventListener("focus", cancelDismiss);
