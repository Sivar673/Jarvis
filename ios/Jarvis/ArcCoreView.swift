//  ArcCoreView.swift
//  The fourth surface.
//
//  The same six states as `web/static/hud/arccore.js`, the overlay and the
//  website, drawn with Canvas and TimelineView instead of SVG. Rithish asked
//  for the thing that "pops up and talks to you, like Siri" — this is that
//  thing, and it had to be the component the other three already use or
//  Jarvis would look like a different product on the phone.
//
//  The constants are copied deliberately rather than abstracted. Four
//  surfaces in three languages cannot share an implementation, so what they
//  share is a table small enough to check by eye:
//
//      IDLE               slow counter-rotating calibration rings
//      LISTENING          radial equalizer driven by real mic amplitude
//      THINKING           accelerated orbital sweep
//      EXECUTING          sweep plus tick pulses, one per tool step
//      AWAITING_APPROVAL  amber, locked targeting reticle, rotation stops
//      KILL_SWITCH        crimson, everything stops
//
//  A rotation that stops is not a decoration. Motion means Jarvis is acting;
//  stillness means it is waiting for you or has been halted. Someone glancing
//  at a phone on a desk should be able to tell those apart without reading.

import SwiftUI

enum ArcState: String, CaseIterable, Sendable {
    case idle = "IDLE"
    case listening = "LISTENING"
    case thinking = "THINKING"
    case executing = "EXECUTING"
    case awaitingApproval = "AWAITING_APPROVAL"
    case killSwitch = "KILL_SWITCH"

    var colour: Color {
        switch self {
        case .awaitingApproval: return Color(red: 1.0, green: 0.690, blue: 0.125)
        case .killSwitch:       return Color(red: 1.0, green: 0.231, blue: 0.306)
        default:                return Color(red: 0.220, green: 0.878, blue: 1.0)
        }
    }

    var spin: Double {
        switch self {
        case .idle: return 0.18
        case .listening: return 0.30
        case .thinking: return 1.10
        case .executing: return 1.40
        case .awaitingApproval, .killSwitch: return 0
        }
    }

    var sweeps: Bool { self == .thinking || self == .executing }
    var pulses: Bool { self == .executing }

    /// What the state means, for VoiceOver and for the label under the core.
    var caption: String {
        switch self {
        case .idle: return "Ready"
        case .listening: return "Listening"
        case .thinking: return "Thinking"
        case .executing: return "Working"
        case .awaitingApproval: return "Waiting for you"
        case .killSwitch: return "Halted"
        }
    }
}

struct ArcCoreView: View {
    var state: ArcState = .idle
    /// 0...1, from the microphone. Only read in `.listening`.
    var amplitude: Double = 0

    private let ringCount = 3

    var body: some View {
        TimelineView(.animation) { timeline in
            Canvas { context, size in
                let t = timeline.date.timeIntervalSinceReferenceDate
                draw(in: &context, size: size, time: t)
            }
        }
        .accessibilityElement()
        .accessibilityLabel("Jarvis")
        .accessibilityValue(state.caption)
    }

    private func draw(in context: inout GraphicsContext,
                      size: CGSize, time: TimeInterval) {
        let centre = CGPoint(x: size.width / 2, y: size.height / 2)
        let radius = min(size.width, size.height) / 2 - 4
        let colour = state.colour

        // Rings counter-rotate: adjacent rings turning opposite ways reads as
        // a mechanism rather than a spinner, which is the whole point of the
        // aesthetic.
        for ring in 0..<ringCount {
            let r = radius * (1.0 - Double(ring) * 0.22)
            let direction: Double = ring.isMultiple(of: 2) ? 1 : -1
            let angle = time * state.spin * direction + Double(ring)
            let gap = 0.18 + Double(ring) * 0.06

            var path = Path()
            path.addArc(center: centre, radius: r,
                        startAngle: .radians(angle),
                        endAngle: .radians(angle + (2 * .pi) * (1 - gap)),
                        clockwise: false)
            context.stroke(path, with: .color(colour.opacity(0.55 - Double(ring) * 0.12)),
                           lineWidth: ring == 0 ? 2 : 1)
        }

        if state.sweeps {
            let angle = time * state.spin * 2.4
            var sweep = Path()
            sweep.addArc(center: centre, radius: radius * 0.86,
                         startAngle: .radians(angle),
                         endAngle: .radians(angle + 0.7), clockwise: false)
            context.stroke(sweep, with: .color(colour), lineWidth: 2.5)
        }

        if state == .listening {
            // Real amplitude, not a canned animation. A bar that moves when
            // the room is silent teaches the user to distrust the display.
            let bars = 12
            for i in 0..<bars {
                let angle = (Double(i) / Double(bars)) * 2 * .pi
                let jitter = sin(time * 6 + Double(i)) * 0.15 + 0.85
                let length = radius * 0.22 * max(0.08, amplitude * jitter)
                let inner = radius * 0.52
                // Explicit CGFloat: `cos` is overloaded for Double and
                // CGFloat, and mixing them here is ambiguous rather than
                // merely untidy — it does not compile.
                let dx = CGFloat(cos(angle))
                let dy = CGFloat(sin(angle))
                let p1 = CGPoint(x: centre.x + dx * CGFloat(inner),
                                 y: centre.y + dy * CGFloat(inner))
                let p2 = CGPoint(x: centre.x + dx * CGFloat(inner + length),
                                 y: centre.y + dy * CGFloat(inner + length))
                var bar = Path()
                bar.move(to: p1)
                bar.addLine(to: p2)
                context.stroke(bar, with: .color(colour), lineWidth: 2)
            }
        }

        if state == .awaitingApproval {
            // A locked reticle: four brackets, no motion. Stillness is the
            // signal that nothing proceeds until the user answers.
            let r = radius * 0.62
            for corner in 0..<4 {
                let base = Double(corner) * (.pi / 2) + .pi / 4
                var bracket = Path()
                bracket.addArc(center: centre, radius: r,
                               startAngle: .radians(base - 0.22),
                               endAngle: .radians(base + 0.22), clockwise: false)
                context.stroke(bracket, with: .color(colour), lineWidth: 2)
            }
        }

        // The core itself. It breathes except when halted, because a frozen
        // core is how "Jarvis has stopped" should look.
        let breathe = state == .killSwitch ? 1.0
            : 1.0 + sin(time * (state.pulses ? 5.0 : 1.6)) * 0.10
        let coreR = radius * 0.17 * breathe
        let core = Path(ellipseIn: CGRect(x: centre.x - coreR, y: centre.y - coreR,
                                          width: coreR * 2, height: coreR * 2))
        context.fill(core, with: .color(colour))
        context.addFilter(.blur(radius: 6))
        context.fill(core, with: .color(colour.opacity(0.5)))
    }
}

/// The Siri-style presentation: a core, a caption, and nothing else.
///
/// Deliberately not a chat window. The thing Rithish described appears, says
/// something and goes away; a transcript is what you open afterwards if you
/// want one.
struct ArcBlobView: View {
    var state: ArcState
    var amplitude: Double = 0
    var spoken: String = ""

    var body: some View {
        VStack(spacing: 18) {
            ArcCoreView(state: state, amplitude: amplitude)
                .frame(width: 148, height: 148)

            Text(spoken.isEmpty ? state.caption : spoken)
                .font(.system(.body, design: .rounded))
                .foregroundStyle(.white.opacity(spoken.isEmpty ? 0.55 : 0.95))
                .multilineTextAlignment(.center)
                .padding(.horizontal, 28)
                .animation(.easeOut(duration: 0.2), value: spoken)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(red: 0.012, green: 0.027, blue: 0.051))
    }
}

#Preview {
    ArcBlobView(state: .listening, amplitude: 0.7)
}
