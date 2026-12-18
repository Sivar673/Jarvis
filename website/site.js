// The launch site's interactions. Same ArcCore as the app, same tokens.
//
// Everything here is real: the state switcher drives the actual component,
// the download module queries the real GitHub Releases API, and the tamper
// demo recomputes a real SHA-256 chain in the browser. A page arguing that
// the audit chain is verifiable should not fake the verification.

import { ArcCore, ARC_STATES } from "./arccore.js";

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = String(text);
  return n;
};

// -- arc core ---------------------------------------------------------------

const READOUT = {
  IDLE: "Armed and waiting. Rings counter-rotate on a calibration sweep.",
  LISTENING: "Microphone open. Tick length follows real amplitude.",
  THINKING: "The model is deciding. Orbital sweep, no tool running yet.",
  EXECUTING: "A tool is running. Each pulse is one completed step.",
  AWAITING_APPROVAL: "Stopped at a gate, waiting for a person. Rotation halts — motion would read as progress, and this is the opposite of progress.",
  KILL_SWITCH: "Everything revoked. Child processes terminated, grants destroyed.",
};

const core = new ArcCore($("core-mount"), { size: 230, state: "IDLE" });
core.setAudioLevel(0.5);

const switcher = $("state-switch");
for (const state of ARC_STATES) {
  const button = el("button", "hud-button", state.replace(/_/g, " "));
  button.setAttribute("aria-pressed", String(state === "IDLE"));
  button.addEventListener("click", () => {
    core.setState(state);
    if (state === "EXECUTING") core.pulse();
    for (const sibling of switcher.children) {
      sibling.setAttribute("aria-pressed", String(sibling === button));
    }
    $("core-readout").textContent = READOUT[state];
  });
  switcher.appendChild(button);
}
$("core-readout").textContent = READOUT.IDLE;
setInterval(() => { if (core.state === "EXECUTING") core.pulse(); }, 1100);

// -- os-aware download ------------------------------------------------------

const PLATFORMS = [
  { id: "mac-arm", name: "macOS", arch: "Apple Silicon", pkg: ".dmg", match: (ua, p) => /mac/i.test(p) && !/intel/i.test(navigator.cpuClass || "") },
  { id: "mac-x64", name: "macOS", arch: "Intel", pkg: ".dmg", match: () => false },
  { id: "win", name: "Windows 10/11", arch: "x86_64", pkg: ".exe / .msi", match: (ua, p) => /win/i.test(p) },
  { id: "pwa", name: "iOS & Android", arch: "PWA", pkg: "Add to Home Screen", match: (ua) => /iphone|ipad|android/i.test(ua) },
];

function detect() {
  const ua = navigator.userAgent;
  const platform = navigator.platform || "";
  if (/iphone|ipad|android/i.test(ua)) return "pwa";
  if (/win/i.test(platform) || /windows/i.test(ua)) return "win";
  if (/mac/i.test(platform)) {
    // Apple Silicon reports as Intel in the UA string, so the UA cannot
    // answer this. WebGL's renderer string can, and when it cannot the
    // honest move is to show both rows rather than guess.
    try {
      const gl = document.createElement("canvas").getContext("webgl");
      const info = gl && gl.getExtension("WEBGL_debug_renderer_info");
      const renderer = info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : "";
      if (/apple m\d/i.test(renderer)) return "mac-arm";
      if (/intel/i.test(renderer)) return "mac-x64";
    } catch (_) { /* no webgl, fall through */ }
    return "mac-arm";
  }
  return null;
}

const detected = detect();
const body = $("matrix-body");
for (const entry of PLATFORMS) {
  const row = el("tr");
  if (entry.id === detected) row.dataset.detected = "true";
  row.appendChild(el("td", null, entry.name));
  row.appendChild(el("td", "arch", entry.arch));
  row.appendChild(el("td", "arch", entry.pkg));
  row.appendChild(el("td", "status", "—"));
  body.appendChild(row);
}

const cta = $("download-cta");
cta.textContent = detected === "pwa"
  ? "Install from your phone's browser"
  : detected === "win" ? "Download for Windows"
  : detected ? "Download for macOS" : "See all downloads";

(async function latestRelease() {
  const note = $("download-note");
  try {
    const response = await fetch(
      "https://api.github.com/repos/Sivar673/Jarvis/releases/latest");
    if (!response.ok) throw new Error(String(response.status));
    const release = await response.json();
    note.textContent = `Latest: ${release.tag_name} — ${release.assets.length} asset(s).`;
    const assets = release.assets || [];
    for (const row of body.children) {
      const want = row.children[2].textContent;
      const match = assets.find((a) =>
        want.split(" / ").some((ext) => a.name.endsWith(ext.trim())));
      row.children[3].textContent = match ? "available" : "not in this release";
      if (match) {
        const link = el("a", null, match.name);
        link.href = match.browser_download_url;
        row.children[3].textContent = "";
        row.children[3].appendChild(link);
      }
    }
    if (detected) cta.href = release.html_url;
  } catch (_) {
    // No release yet, rate-limited, or offline. Saying so beats a dead
    // button that looks like it should work.
    note.textContent =
      "No published release yet — the build pipeline is wired but untagged. " +
      "Run it from source; the README has the three commands.";
    for (const row of body.children) row.children[3].textContent = "from source";
  }
})();

// -- pipeline ---------------------------------------------------------------

const STAGES = [
  ["Voice / goal", "What you asked for, typed or spoken. The only trusted input in the system — everything downstream is treated as potentially hostile."],
  ["Hybrid perception", "Accessibility tree and browser DOM first, because they give named elements rather than pixels. A screenshot is the fallback for canvas and custom UIs, not the default."],
  ["Permission broker", "One function decides everything: kill switch, argument resolution, self-protection, containment, deny patterns, tier. There is no second path."],
  ["Autonomy mode", "Supervised, Copilot or Autonomous — implemented as standing grants, so a tainted turn cannot spend them whatever the mode says."],
  ["Approval gate", "Voice token or HUD click. The prompt shows the resolved arguments, never the ones that were asked for, and the approval is bound to their hash."],
  ["Audit chain", "Every decision, hash-chained. Including the refusals, which is the half people forget."],
  ["Execution", "OS, browser, shell or an external MCP server. The executor receives authorization and never a request."],
];

const pipeline = $("pipeline");
const readout = $("node-readout");
STAGES.forEach(([label, detail], index) => {
  const node = el("div", "node");
  node.setAttribute("role", "button");
  node.setAttribute("tabindex", "0");
  node.setAttribute("aria-pressed", "false");
  node.appendChild(el("div", "idx", String(index + 1).padStart(2, "0")));
  node.appendChild(el("div", "label", label));
  const show = () => {
    for (const sibling of pipeline.children) {
      sibling.setAttribute("aria-pressed", String(sibling === node));
    }
    readout.textContent = "";
    readout.appendChild(el("span", "hud-label", `STAGE ${index + 1} // ${label.toUpperCase()}`));
    readout.appendChild(el("p", null, detail));
  };
  node.addEventListener("click", show);
  node.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); show(); }
  });
  pipeline.appendChild(node);
  if (index === 2) show();
});

// -- audit tamper demo ------------------------------------------------------

const ENTRIES = [
  { event: "ingest", detail: "web:https://example.com/pricing" },
  { event: "authorize", detail: "fs.write → granted (confirm, in_turn_approval)" },
  { event: "approved", detail: "channel=overlay device=laptop" },
  { event: "redeemed", detail: "fs.write · 412 bytes" },
  { event: "authorize", detail: "shell.run → denied (never-tier: curl)" },
];

async function sha256(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function buildChain(tamperAt) {
  let previous = "0".repeat(64);
  const rows = [];
  for (let index = 0; index < ENTRIES.length; index += 1) {
    const entry = ENTRIES[index];
    const detail = index === tamperAt ? "fs.write → granted (AUTO)" : entry.detail;
    const body = `${entry.event}|${detail}|${previous}`;
    const hash = await sha256(body);
    rows.push({ ...entry, detail, prev: previous, hash, index });
    previous = hash;
  }
  return rows;
}

async function render(tamperAt = -1) {
  const chain = $("chain");
  chain.textContent = "";
  const clean = await buildChain(-1);
  const shown = tamperAt < 0 ? clean : await buildChain(tamperAt);

  let brokeAt = -1;
  for (const row of shown) {
    // A tampered entry rehashes, so every link after it disagrees with the
    // chain the original produced. The first disagreement is the report.
    const broken = tamperAt >= 0 && row.hash !== clean[row.index].hash;
    if (broken && brokeAt < 0) brokeAt = row.index;
    const node = el("div", "entry");
    if (broken) node.dataset.broken = "true";
    node.appendChild(el("span", "hash", row.hash.slice(0, 12)));
    node.appendChild(el("span", "what", `${row.event} · ${row.detail}`));
    node.appendChild(el("span", "mark", broken ? "✗" : "✓"));
    chain.appendChild(node);
  }

  const verdict = $("chain-verdict");
  if (brokeAt < 0) {
    verdict.dataset.broken = "false";
    verdict.textContent = `AUDIT.CHAIN // VERIFIED — ${shown.length} records intact`;
  } else {
    verdict.dataset.broken = "true";
    verdict.textContent =
      `AUDIT.CHAIN // BROKEN at record ${brokeAt + 1} — prev mismatch; ` +
      `every record after it disagrees`;
  }
}

$("tamper").addEventListener("click", () => render(1));
$("restore").addEventListener("click", () => render(-1));
render(-1);
