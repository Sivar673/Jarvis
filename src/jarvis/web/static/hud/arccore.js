// <ArcCore> — the concentric telemetry ring, shared by every surface.
//
// Dependency-free SVG and a requestAnimationFrame loop. No framework,
// because this has to drop into the Tauri overlay (plain scripts, strict
// CSP, no bundler), the web app, the PWA and the marketing site without
// four different build setups.
//
// ## The states mean things
//
//   IDLE               slow counter-rotating calibration rings
//   LISTENING          radial equalizer driven by real mic amplitude
//   THINKING           accelerated orbital sweep
//   EXECUTING          sweep plus tick pulses, one per tool step
//   AWAITING_APPROVAL  amber, locked targeting reticle, rotation stops
//   KILL_SWITCH        crimson, everything stops
//
// Rotation stopping for the last two is deliberate. Motion reads as
// progress, and both of those states are the opposite of progress: one is
// waiting for a person, the other is stopped. An amber ring that kept
// spinning would say "working" while the whole point is that it is not.

const STATES = {
  IDLE: { colour: "#38E0FF", spin: 0.18, sweep: 0, pulse: 0 },
  LISTENING: { colour: "#38E0FF", spin: 0.3, sweep: 0, pulse: 0 },
  THINKING: { colour: "#38E0FF", spin: 1.1, sweep: 1, pulse: 0 },
  EXECUTING: { colour: "#38E0FF", spin: 1.4, sweep: 1, pulse: 1 },
  AWAITING_APPROVAL: { colour: "#FFB020", spin: 0, sweep: 0, pulse: 0 },
  KILL_SWITCH: { colour: "#FF3B4E", spin: 0, sweep: 0, pulse: 0 },
};

const NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    node.setAttribute(key, String(value));
  }
  return node;
}

/** Dashed ring made of evenly spaced segments. */
function segmentedRing(radius, segments, width, gap) {
  const circumference = 2 * Math.PI * radius;
  const dash = circumference / segments - gap;
  const ring = svg("circle", {
    cx: 0, cy: 0, r: radius, fill: "none", "stroke-width": width,
    "stroke-dasharray": `${dash} ${gap}`, "stroke-linecap": "butt",
  });
  return ring;
}

export class ArcCore {
  /**
   * @param {HTMLElement} mount
   * @param {{size?: number, state?: string, reducedMotion?: boolean}} options
   */
  constructor(mount, options = {}) {
    this.size = options.size || 220;
    this.state = options.state || "IDLE";
    this.audioLevel = 0;
    this.pulses = [];
    this.angle = 0;
    this.frame = null;
    this.reduced = options.reducedMotion !== undefined
      ? options.reducedMotion
      : window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const half = this.size / 2;
    this.root = svg("svg", {
      width: this.size, height: this.size,
      viewBox: `${-half} ${-half} ${this.size} ${this.size}`,
      role: "img", "aria-label": "Jarvis status",
    });

    const unit = half / 110;
    this.outer = segmentedRing(96 * unit, 48, 2 * unit, 6 * unit);
    this.mid = segmentedRing(74 * unit, 24, 3 * unit, 10 * unit);
    this.inner = svg("circle", {
      cx: 0, cy: 0, r: 52 * unit, fill: "none", "stroke-width": 1 * unit,
      opacity: 0.35,
    });
    this.sweep = svg("path", {
      d: `M 0 ${-86 * unit} A ${86 * unit} ${86 * unit} 0 0 1 ${74 * unit} ${-44 * unit}`,
      fill: "none", "stroke-width": 3 * unit, "stroke-linecap": "round",
      opacity: 0,
    });
    this.core = svg("circle", { cx: 0, cy: 0, r: 20 * unit, opacity: 0.9 });
    this.reticle = svg("g", { opacity: 0 });
    for (const rotation of [0, 90, 180, 270]) {
      const bracket = svg("path", {
        d: `M ${-14 * unit} ${-62 * unit} L ${-14 * unit} ${-54 * unit} L ${-6 * unit} ${-54 * unit}`,
        fill: "none", "stroke-width": 2 * unit, "stroke-linecap": "square",
        transform: `rotate(${rotation})`,
      });
      this.reticle.appendChild(bracket);
    }
    this.bars = svg("g", { opacity: 0 });
    this.barNodes = [];
    for (let index = 0; index < 36; index += 1) {
      const bar = svg("line", {
        x1: 0, y1: -60 * unit, x2: 0, y2: -68 * unit,
        "stroke-width": 2 * unit, "stroke-linecap": "round",
        transform: `rotate(${index * 10})`,
      });
      this.barNodes.push(bar);
      this.bars.appendChild(bar);
    }
    this.pulseLayer = svg("g", {});

    this.spinGroup = svg("g", {});
    this.spinGroup.appendChild(this.outer);
    this.counterGroup = svg("g", {});
    this.counterGroup.appendChild(this.mid);

    this.root.appendChild(this.inner);
    this.root.appendChild(this.spinGroup);
    this.root.appendChild(this.counterGroup);
    this.root.appendChild(this.bars);
    this.root.appendChild(this.pulseLayer);
    this.root.appendChild(this.sweep);
    this.root.appendChild(this.reticle);
    this.root.appendChild(this.core);

    this.unit = unit;
    mount.appendChild(this.root);
    this.setState(this.state);
    this.start();
  }

  setState(next) {
    if (!STATES[next]) return;
    this.state = next;
    const spec = STATES[next];
    for (const node of [this.outer, this.mid, this.inner, this.sweep]) {
      node.setAttribute("stroke", spec.colour);
    }
    this.core.setAttribute("fill", spec.colour);
    for (const bar of this.barNodes) bar.setAttribute("stroke", spec.colour);
    for (const bracket of this.reticle.children) {
      bracket.setAttribute("stroke", spec.colour);
    }
    this.sweep.setAttribute("opacity", spec.sweep ? 0.9 : 0);
    this.bars.setAttribute("opacity", next === "LISTENING" ? 1 : 0);
    this.reticle.setAttribute("opacity", next === "AWAITING_APPROVAL" ? 1 : 0);
    this.root.setAttribute("aria-label", `Jarvis status: ${next.toLowerCase().replace(/_/g, " ")}`);
  }

  /** @param {number} level 0..1 from the mic */
  setAudioLevel(level) {
    this.audioLevel = Math.max(0, Math.min(1, level || 0));
  }

  /** One data tick, emitted per tool step so execution is visibly granular. */
  pulse() {
    if (this.reduced) return;
    this.pulses.push({ born: performance.now() });
    if (this.pulses.length > 6) this.pulses.shift();
  }

  start() {
    if (this.frame !== null) return;
    let last = performance.now();
    const tick = (now) => {
      const delta = Math.min((now - last) / 1000, 0.1);
      last = now;
      this.render(now, delta);
      this.frame = requestAnimationFrame(tick);
    };
    this.frame = requestAnimationFrame(tick);
  }

  stop() {
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
  }

  render(now, delta) {
    const spec = STATES[this.state];
    if (!this.reduced) {
      this.angle += spec.spin * delta * 60;
      this.spinGroup.setAttribute("transform", `rotate(${this.angle})`);
      this.counterGroup.setAttribute("transform", `rotate(${-this.angle * 0.6})`);
      if (spec.sweep) {
        this.sweep.setAttribute("transform", `rotate(${this.angle * 2.2})`);
      }
    }

    if (this.state === "LISTENING") {
      // Audio-reactive: each tick's length is the amplitude plus a little
      // per-bar variation, so it reads as a spectrum and not a pulsing ring.
      const unit = this.unit;
      this.barNodes.forEach((bar, index) => {
        const wobble = 0.55 + 0.45 * Math.sin(now / 160 + index * 0.7);
        const length = (6 + this.audioLevel * 26 * wobble) * unit;
        bar.setAttribute("y2", String(-60 * unit - length));
      });
    }

    if (this.pulses.length) {
      while (this.pulseLayer.firstChild) {
        this.pulseLayer.removeChild(this.pulseLayer.firstChild);
      }
      this.pulses = this.pulses.filter((p) => now - p.born < 900);
      for (const pulse of this.pulses) {
        const age = (now - pulse.born) / 900;
        const ring = svg("circle", {
          cx: 0, cy: 0, r: (24 + age * 74) * this.unit, fill: "none",
          stroke: STATES[this.state].colour,
          "stroke-width": 1.5 * this.unit,
          opacity: String((1 - age) * 0.5),
        });
        this.pulseLayer.appendChild(ring);
      }
    }
  }

  destroy() {
    this.stop();
    if (this.root.parentNode) this.root.parentNode.removeChild(this.root);
  }
}

export const ARC_STATES = Object.keys(STATES);
