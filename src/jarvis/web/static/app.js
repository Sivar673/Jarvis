// Jarvis web client. Renders what the backend says and nothing else.
//
// ## The one rule, same as the overlay's
//
// **Nothing from the server is inserted as markup.** Every value goes in
// through `textContent`. Model output and tool arguments are
// attacker-influenced by construction — that is the whole premise of the
// permission layer behind this page — so the only thing keeping a reply from
// forging an approval dialog is that it cannot escape its text node.
//
// The page holds no policy. It does not decide what is allowed, does not cache
// an approval, and does not know what a tier means beyond printing it. When it
// wants to know whether something is permitted it asks and shows the answer.

// Pairing token. The desktop never needs one — the server waves through
// anything arriving from loopback — so this stays empty there. A phone picks
// it up from the ?token= in the pairing link on first load and keeps it, so
// the link is only needed once and the token stops riding in the URL where a
// screenshot or a history entry would carry it.
const TOKEN_KEY = "jarvis.token";
function pairingToken() {
  const fromUrl = new URLSearchParams(location.search).get("token");
  if (fromUrl) {
    localStorage.setItem(TOKEN_KEY, fromUrl);
    history.replaceState({}, "", location.pathname);
    return fromUrl;
  }
  return localStorage.getItem(TOKEN_KEY) || "";
}

function authHeaders(extra) {
  const headers = Object.assign({}, extra || {});
  const token = pairingToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  return headers;
}

import { ArcCore } from "/static/hud/arccore.js";

let core = null;

/** The Arc Core's state is derived from what the backend reports, never set
 *  independently — two sources for "what is Jarvis doing" is how a ring ends
 *  up spinning next to an idle machine. */
function setCoreState(state, label) {
  if (core) core.setState(state);
  const node = $("core-state");
  if (node) {
    node.textContent = "";
    node.appendChild(document.createTextNode(label || state.replace(/_/g, " ")));
  }
}

const api = {
  async get(path) {
    const response = await fetch(path, { headers: authHeaders() });
    if (response.status === 401) throw new Error("not paired with this Jarvis");
    if (!response.ok) throw new Error(`${path} -> ${response.status}`);
    return response.json();
  },
  async post(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {}),
    });
    if (!response.ok) {
      let detail = `${response.status}`;
      try {
        detail = (await response.json()).detail || detail;
      } catch (_) { /* a non-JSON error body is still an error */ }
      throw new Error(detail);
    }
    return response.json();
  },
};

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
};
const $ = (id) => document.getElementById(id);
const clear = (node) => { while (node.firstChild) node.removeChild(node.firstChild); };

let state = { status: null, chosenProvider: null, providers: [] };

// -- status bar -----------------------------------------------------------

function paintBar() {
  const provider = state.status?.provider;
  const pill = $("provider-pill");
  clear(pill);
  pill.appendChild(document.createTextNode("CORE"));
  const sep = el("span", "sep", "//");
  pill.appendChild(sep);
  pill.appendChild(el("em", null, provider ? provider.name : "…"));
  pill.dataset.state = provider?.ready ? "ok" : "bad";

  const mode = state.status?.autonomy?.mode || "supervised";
  const select = $("mode-select");
  if (select && select.value !== mode) select.value = mode;
  if (select) select.dataset.mode = mode;

  const halted = (state.status?.killswitch || "").toLowerCase().includes("engaged");
  $("halt-btn").textContent = halted ? "RESUME" : "KILL";
  if (halted) setCoreState("KILL_SWITCH", "SYS.BROKER // HALTED");
  // The web client has no local pending-approval variable — that one lives
  // in the overlay. Here the server is the source of truth, which is also
  // the right answer: a second device may have answered the prompt.
  else if (!state.status?.pending_approval) setCoreState("IDLE", "SYS.BROKER // ARMED");
}

async function refresh() {
  state.status = await api.get("/api/status");
  paintBar();
  return state.status;
}

// -- wizard ---------------------------------------------------------------

function showStep(n) {
  [1, 2, 3].forEach((i) => $(`step-${i}`).classList.toggle("active", i === n));
}

function paintProviders(providers) {
  const list = $("provider-list");
  clear(list);
  providers.forEach((provider) => {
    const row = el("div", "provider");
    row.appendChild(el("span", "dot " + (provider.ready ? "ok" : "bad")));
    const body = el("div");
    body.appendChild(el("div", "name", provider.name));
    body.appendChild(el("div", "why", provider.ready
      ? (provider.detail || "ready")
      : (provider.setup_hint || provider.detail || "")));
    row.appendChild(body);
    row.addEventListener("click", () => {
      state.chosenProvider = provider;
      document.querySelectorAll(".provider").forEach((n) => n.classList.remove("selected"));
      row.classList.add("selected");
      $("key-field").classList.toggle("hidden", !provider.needs_key);
      $("provider-status").textContent = provider.ready ? "" : (provider.detail || "");
      if (provider.models && provider.models.length) {
        $("model-name").placeholder = provider.models.join(", ").slice(0, 80);
      }
    });
    list.appendChild(row);
  });
}

async function bootWizard() {
  state.providers = await api.get("/api/providers");
  paintProviders(state.providers);
  const roots = $("roots-list");
  clear(roots);
  (state.status.roots || []).forEach((root) => roots.appendChild(el("div", "item", root)));
  if (!state.status.roots?.length) {
    roots.appendChild(el("div", "item", "No roots declared — edit policy.toml before Jarvis can touch anything."));
  }
  showStep(1);
}

$("save-provider").addEventListener("click", async () => {
  if (!state.chosenProvider) {
    $("provider-status").textContent = "Pick one first.";
    return;
  }
  $("save-provider").disabled = true;
  try {
    await api.post("/api/settings", {
      provider: state.chosenProvider.name,
      model: $("model-name").value.trim(),
      api_key: $("api-key").value.trim() || undefined,
    });
    await refresh();
    $("provider-status").textContent = state.status.provider.ready
      ? "Connected."
      : state.status.provider.detail || "Saved, but not reachable yet.";
    showStep(2);
    await paintKnowledge();
  } catch (error) {
    $("provider-status").textContent = String(error.message || error);
  } finally {
    $("save-provider").disabled = false;
  }
});

async function paintKnowledge() {
  const { stats, sources } = await api.get("/api/knowledge");
  const list = $("knowledge-list");
  clear(list);
  list.appendChild(el("div", "item",
    `${stats.chunks} chunk(s) from ${stats.sources} file(s) · ${stats.mode}`));
  sources.slice(0, 40).forEach((source) =>
    list.appendChild(el("div", "item", `${source.name} — ${source.chunks} chunk(s)`)));
}

$("add-knowledge").addEventListener("click", async () => {
  const path = $("knowledge-path").value.trim();
  if (!path) return;
  $("add-knowledge").disabled = true;
  $("knowledge-status").textContent = "Indexing…";
  try {
    const result = await api.post("/api/knowledge/add", { path });
    $("knowledge-status").textContent =
      `Indexed ${result.chunks} chunk(s); skipped ${result.files_skipped} file(s).`;
    await paintKnowledge();
  } catch (error) {
    $("knowledge-status").textContent = String(error.message || error);
  } finally {
    $("add-knowledge").disabled = false;
  }
});

$("skip-knowledge").addEventListener("click", () => showStep(3));

$("finish").addEventListener("click", async () => {
  const autonomous = document.querySelector('input[name="mode"]:checked').value === "auto";
  await api.post("/api/settings", { onboarded: true });

  // Learn about the user before the first turn, so the first answer already
  // knows who it is talking to. Pressing Finish is the approval: see the
  // endpoint's own note on why the confirm tier does not apply here.
  // A scan that fails must not block setup — it can be re-run from chat.
  let learned = null;
  try {
    learned = await api.post("/api/profile/scan", {});
  } catch (err) {
    learned = null;
  }
  if (autonomous) {
    await api.post("/api/autonomy", { enabled: true, ttl_minutes: 60 });
  }
  await refresh();
  $("wizard").classList.add("hidden");
  $("chat").classList.remove("hidden");
  if (learned && learned.facts) {
    addMessage("system",
      `Learned ${learned.facts} thing(s) about you from this machine` +
      (learned.withheld
        ? `, and held back ${learned.withheld} judged too sensitive to send.`
        : "."));
  }
  addMessage("system", autonomous
    ? "Autonomous mode is on for an hour. Anything that reads a web page or your documents will still ask."
    : "Ready. Jarvis will ask before it changes anything.");
});

// -- chat -----------------------------------------------------------------

function addMessage(role, text) {
  const node = el("div", `msg ${role}`, text);
  $("messages").appendChild(node);
  node.scrollIntoView({ block: "end" });
  return node;
}

function addToolBlock(parent, tool) {
  const block = el("div", "tool" + (tool.ok ? "" : " failed"),
    `${tool.name} → ${tool.ok ? "ok" : "refused"}\n${tool.text}`);
  parent.appendChild(block);
}

// Live step telemetry. A tool round produces no tokens, so without this the
// reply bubble sits empty for the length of a model call and the app reads as
// hung — which is what the "4.5 second" complaint actually was.
function stepLine(container, step) {
  const id = `step-${step.round}-${step.name || "round"}`;
  let line = container.querySelector(`[data-step="${id}"]`);
  if (!line) {
    line = el("div", "tool running");
    line.dataset.step = id;
    container.appendChild(line);
  }
  if (step.kind === "round_start") {
    line.textContent = `· thinking (round ${step.round})`;
  } else if (step.kind === "tool_start") {
    const args = Object.entries(step.args || {})
      .map(([k, v]) => `${k}=${String(v).slice(0, 60)}`).join(" ");
    line.textContent = `▸ ${step.name} ${args}`.trim();
  } else if (step.kind === "tool_end") {
    line.classList.remove("running");
    line.classList.add(step.ok ? "ok" : "failed");
    const head = `${step.ok ? "✓" : "✗"} ${step.name} · ${step.elapsed_ms}ms`;
    line.textContent = `${head}\n${(step.detail || "").slice(0, 400)}`;
  }
  line.scrollIntoView({ block: "end" });
}

function showApproval(pending) {
  setCoreState("AWAITING_APPROVAL", "GATE // AWAITING YOU");
  const panel = $("approval");
  clear(panel);
  panel.classList.remove("hidden");
  panel.appendChild(el("div", "name", "Approve this action?"));
  // A <pre> with textContent: the prompt is broker-built, but it quotes tool
  // arguments, and those came from the model.
  panel.appendChild(el("pre", null, pending.prompt));
  const row = el("div", "row");
  const yes = el("button", "hud-button", "APPROVE");
  yes.dataset.kind = "approve";
  const no = el("button", "hud-button", "DENY");
  yes.addEventListener("click", async () => {
    yes.disabled = no.disabled = true;
    try {
      const result = await api.post("/api/approval", { approve: true });
      panel.classList.add("hidden");
      const node = addMessage("assistant", "Approved.");
      if (result.tool) addToolBlock(node, result.tool);
      await refresh();
    } catch (error) {
      panel.appendChild(el("div", "sub", String(error.message || error)));
      yes.disabled = no.disabled = false;
    }
  });
  no.addEventListener("click", async () => {
    await api.post("/api/approval", { approve: false });
    panel.classList.add("hidden");
    addMessage("system", "Declined. Nothing was changed.");
  });
  row.appendChild(yes);
  row.appendChild(no);
  panel.appendChild(row);
}

async function send(text) {  // eslint-disable-line no-unused-vars
  addMessage("user", text);
  const reply = addMessage("assistant", "");
  const steps = el("div", "steps");
  const meta = el("div", "meta", "thinking…");
  reply.appendChild(steps);
  reply.appendChild(meta);

  const response = await fetch("/api/chat", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ message: text }),
  });
  if (!response.ok || !response.body) {
    meta.textContent = `error: HTTP ${response.status}`;
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let streamed = "";

  // Minimal SSE parse: frames are separated by a blank line, and each frame
  // here has exactly one `event:` and one `data:`.
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop() || "";
    for (const frame of frames) {
      const kind = (frame.match(/^event:\s*(.+)$/m) || [])[1];
      const raw = (frame.match(/^data:\s*(.+)$/m) || [])[1];
      if (!kind || !raw) continue;
      let payload;
      try { payload = JSON.parse(raw); } catch (_) { continue; }

      if (kind === "chunk") {
        streamed += payload.text || "";
        // textContent replaces children, so the step lines and meta have to
        // be re-attached rather than assumed still present.
        reply.textContent = streamed;
        reply.appendChild(steps);
        reply.appendChild(meta);
      } else if (kind === "step") {
        if (payload.kind !== "done") stepLine(steps, payload);
        if (payload.kind === "round_start") {
          setCoreState("THINKING", `EXEC // ROUND ${payload.round}`);
          if (!streamed) meta.textContent = "working…";
        } else if (payload.kind === "tool_start") {
          setCoreState("EXECUTING", `EXEC // ${payload.name}`);
        } else if (payload.kind === "tool_end") {
          if (core) core.pulse();
        }
      } else if (kind === "done") {
        finishTurn(reply, meta, payload, streamed, steps);
      }
    }
  }
}

function finishTurn(reply, meta, payload, streamed, steps) {
  if (payload.error) {
    meta.textContent = `error: ${payload.error}`;
    return;
  }
  reply.textContent = payload.reply || streamed || "(no reply)";
  if (steps) reply.appendChild(steps);
  reply.appendChild(meta);

  const bits = [];
  if (payload.citations?.length) bits.push(`sources: ${payload.citations.join(", ")}`);
  if (payload.tainted) bits.push("this turn read untrusted content, so changes still need approval");
  if (payload.rounds > 1) bits.push(`${payload.rounds} rounds`);
  if (payload.stopped_looping) bits.push("stopped: repeated itself");
  bits.push(`${payload.elapsed_ms}ms`);
  meta.textContent = bits.join(" · ");

  if (payload.elapsed_ms) {
    const lat = $("latency-pill");
    if (lat) { clear(lat); lat.appendChild(document.createTextNode("LAT"));
               lat.appendChild(el("span", "sep", "//"));
               lat.appendChild(el("em", "hud-num", `${payload.elapsed_ms}ms`)); }
  }
  if (payload.halted) addMessage("system", "Stopped — the kill switch is engaged.");
  if (payload.pending_approval) showApproval(payload.pending_approval);
  else setCoreState("IDLE", "SYS.BROKER // ARMED");
}

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("input");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  input.style.height = "auto";
  $("send").disabled = true;
  try {
    await send(text);
  } catch (error) {
    addMessage("system", `error: ${error.message || error}`);
  } finally {
    $("send").disabled = false;
    input.focus();
  }
});

$("input").addEventListener("input", (event) => {
  event.target.style.height = "auto";
  event.target.style.height = `${Math.min(event.target.scrollHeight, 140)}px`;
});
$("input").addEventListener("keydown", (event) => {
  // Enter sends, shift+Enter newlines. On a touch keyboard Enter is a
  // newline, so the Send button is the only reliable path there.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

// -- settings and halt ------------------------------------------------------

$("settings-btn").addEventListener("click", async () => {
  const status = await refresh();
  const body = $("settings-body");
  clear(body);

  const summary = el("div", "list");
  summary.appendChild(el("div", "item", `provider: ${status.provider.name} — ${status.provider.detail || "ready"}`));
  summary.appendChild(el("div", "item", `knowledge: ${status.knowledge.chunks} chunk(s), ${status.knowledge.mode}`));
  summary.appendChild(el("div", "item", `tools: ${status.tools.join(", ") || "none"}`));
  summary.appendChild(el("div", "item", `roots: ${status.roots.join(", ") || "none"}`));
  summary.appendChild(el("div", "item", `kill switch: ${status.killswitch}`));
  body.appendChild(summary);

  const row = el("div", "row");
  const toggle = el("button", "hud-button",
    status.autonomy.enabled ? "Turn autonomous mode off" : "Turn autonomous mode on");
  toggle.addEventListener("click", async () => {
    await api.post("/api/autonomy", { enabled: !status.autonomy.enabled, ttl_minutes: 60 });
    $("settings-btn").click();
  });
  const rerun = el("button", "hud-button", "Run the setup wizard again");
  rerun.addEventListener("click", async () => {
    await api.post("/api/settings", { onboarded: false });
    location.reload();
  });
  row.appendChild(toggle);
  row.appendChild(rerun);
  body.appendChild(row);

  $("chat").classList.add("hidden");
  $("wizard").classList.add("hidden");
  $("settings").classList.remove("hidden");
});

$("close-settings").addEventListener("click", () => {
  $("settings").classList.add("hidden");
  $("chat").classList.remove("hidden");
});

const modeSelect = $("mode-select");
if (modeSelect) {
  modeSelect.addEventListener("change", async (event) => {
    const mode = event.target.value;
    try {
      const report = await api.post("/api/mode", { mode, ttl_minutes: 60 });
      await refresh();
      const withheld = (report.withheld || []).join(", ");
      addMessage("system",
        `Mode: ${mode.toUpperCase()}. Running unprompted: ` +
        `${(report.granted || []).join(", ") || "nothing"}.` +
        (withheld ? ` Still asks: ${withheld}.` : "") +
        " Anything that reads a web page or your documents still asks.");
    } catch (error) {
      addMessage("system", `Could not change mode: ${error.message || error}`);
      await refresh();
    }
  });
}

$("halt-btn").addEventListener("click", async () => {
  const halted = (state.status?.killswitch || "").toLowerCase().includes("engaged");
  await api.post(halted ? "/api/killswitch/release" : "/api/killswitch");
  await refresh();
  addMessage("system", halted ? "Kill switch released." : "Kill switch engaged — all tool access is revoked.");
});

// -- install ----------------------------------------------------------------

// The service worker caches the shell so the app opens on a phone that has
// left Wi-Fi and can say "cannot reach your desktop" instead of showing a
// browser error. It never caches the API — see sw.js.
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js", { scope: "/" })
      .catch(() => { /* an uninstallable page is still a usable page */ });
  });
}

// -- boot -------------------------------------------------------------------

(async function boot() {
  try {
    const mount = $("core-mount");
    if (mount) core = new ArcCore(mount, { size: 150, state: "IDLE" });
    const status = await refresh();
    if (status.settings.onboarded) {
      $("chat").classList.remove("hidden");
      addMessage("system", `Ready — ${status.provider.name}${status.provider.ready ? "" : " (not reachable)"}.`);
    } else {
      $("wizard").classList.remove("hidden");
      await bootWizard();
    }
  } catch (error) {
    document.body.appendChild(el("pre", null, `Jarvis failed to start: ${error.message || error}`));
  }
})();
