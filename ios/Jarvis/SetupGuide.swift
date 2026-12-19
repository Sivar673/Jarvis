//  SetupGuide.swift — what is on, what is not, and where to turn it on.
//
//  The same argument as `jarvis setup` on the Mac: a list of instructions
//  does not survive first run, because what a new user needs is not "here
//  are eight steps" but "which of the eight is the one that is not working".
//
//  Most of these cannot be checked from inside an app. Whether a Vocal
//  Shortcut exists, whether the Action button is bound, whether a Back Tap
//  is set — iOS exposes none of that, by design. Claiming to know would be
//  worse than admitting it, so each row says honestly whether it is
//  *checked* or *remembered*: checked rows probe something real, remembered
//  rows are ticked by the user and mean only "I have done this".

import SwiftUI

struct SetupStep: Identifiable {
    let id: String
    let title: String
    let detail: String
    let checked: Bool
    /// nil when the app genuinely cannot tell.
    let done: Bool?
}

@MainActor
struct SetupGuideView: View {
    @Environment(JarvisSession.self) private var session
    @AppStorage("setup.remembered") private var rememberedRaw = ""

    private var remembered: Set<String> {
        Set(rememberedRaw.split(separator: ",").map(String.init))
    }

    private var steps: [SetupStep] {
        [
            SetupStep(
                id: "pair",
                title: "Pair with your Mac",
                detail: "Run `jarvis pair` on your Mac and tap the link it "
                      + "prints. Everything else needs this first.",
                checked: true,
                done: session.pairing != nil),
            SetupStep(
                id: "reachable",
                title: "Your Mac is answering",
                detail: "Jarvis is only ever talking to your own machine. "
                      + "If this is off, check your Mac is awake and "
                      + "`jarvis serve` is running.",
                checked: true,
                done: session.macReachable),
            SetupStep(
                id: "mic",
                title: "Microphone",
                detail: "Asked for the first time you speak to Jarvis.",
                checked: true,
                done: session.microphoneAllowed),
            SetupStep(
                id: "vocal",
                title: "Say “Jarvis” without touching the phone",
                detail: "Settings → Accessibility → Vocal Shortcuts → Set Up, "
                      + "and pick “Ask Jarvis”. iOS does not let an app "
                      + "create this for you.",
                checked: false,
                done: nil),
            SetupStep(
                id: "action",
                title: "Action button",
                detail: "Settings → Action Button → Shortcut → Ask Jarvis.",
                checked: false,
                done: nil),
            SetupStep(
                id: "backtap",
                title: "Back Tap to stop everything",
                detail: "Settings → Accessibility → Touch → Back Tap → "
                      + "Double Tap → Halt Jarvis. Worth doing: it works "
                      + "even when the main path is the problem.",
                checked: false,
                done: nil),
            SetupStep(
                id: "brief",
                title: "Morning brief",
                detail: "Shortcuts → Automation → Time of Day, or “When I "
                      + "stop sleeping” → Jarvis morning brief. iOS has no "
                      + "“I woke up” signal an app can ask for.",
                checked: false,
                done: nil),
            SetupStep(
                id: "watch",
                title: "Apple Watch",
                detail: "Installs with this app. It pairs itself — you never "
                      + "type a token on a watch.",
                checked: true,
                done: session.watchInstalled),
        ]
    }

    var body: some View {
        List {
            Section {
                ForEach(steps) { step in
                    row(step)
                }
            } header: {
                Text("Setup")
            } footer: {
                Text("Rows without a tick box are ones iOS does not let this "
                   + "app check. They are ticked by you, and mean only that "
                   + "you have done them.")
            }
        }
        .listStyle(.insetGrouped)
    }

    @ViewBuilder
    private func row(_ step: SetupStep) -> some View {
        let satisfied = step.checked ? (step.done ?? false)
                                     : remembered.contains(step.id)
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: satisfied ? "checkmark.circle.fill" : "circle")
                .foregroundStyle(satisfied
                    ? Color(red: 0.22, green: 0.88, blue: 1.0)
                    : Color.secondary)
                .font(.title3)
                .onTapGesture {
                    guard !step.checked else { return }
                    toggle(step.id)
                }

            VStack(alignment: .leading, spacing: 3) {
                Text(step.title).font(.body)
                Text(step.detail)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if !step.checked {
                    Text("not checked — tick when done")
                        .font(.caption2)
                        .foregroundStyle(Color(red: 1.0, green: 0.69, blue: 0.13))
                }
            }
        }
        .padding(.vertical, 2)
    }

    private func toggle(_ id: String) {
        var now = remembered
        if now.contains(id) { now.remove(id) } else { now.insert(id) }
        rememberedRaw = now.sorted().joined(separator: ",")
    }
}
