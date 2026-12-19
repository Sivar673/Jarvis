//  JarvisIntents.swift
//  One intent, six triggers.
//
//  Rithish asked for a Vocal Shortcut phrase, the Action button, Back Tap, a
//  Lock Screen widget, Control Center, CarPlay, and a morning brief on alarm
//  or Wake Up. Those read like seven features. They are one App Intent and
//  seven ways iOS can reach it — Apple exposes a single mechanism to all of
//  them, and the useful move is to implement it once and let the user wire
//  whichever triggers they want.
//
//  What this cannot do, and the docs should not pretend otherwise:
//
//  - **A Vocal Shortcut is set up by the user**, in Settings →
//    Accessibility → Vocal Shortcuts. No app may register a hotword for
//    itself. "Jarvis" as a spoken trigger is one tap for Rithish and
//    impossible for me.
//  - **Nothing here listens in the background.** iOS does not grant an app
//    an always-open microphone, and a build that tried would be rejected and
//    would flatten the battery first. Hands-free "Jarvis" on a phone in a
//    pocket runs through Siri's own wake path, which means the Vocal
//    Shortcut, not through code in this file.
//  - **CarPlay needs an entitlement from Apple**, granted per app and only
//    for allowed categories (`ios/README.md`). Until then, Siri running this
//    intent already works in CarPlay, which is most of the value.

import AppIntents
import Foundation

/// Ask Jarvis something. The intent every trigger ends up calling.
struct AskJarvisIntent: AppIntent {
    static var title: LocalizedStringResource = "Ask Jarvis"
    static var description = IntentDescription(
        "Send a request to Jarvis on your Mac and speak the answer.")

    /// Brings the app forward so the core is visible while it answers.
    /// A spoken answer with no visible state is how you end up unsure
    /// whether it heard you.
    static var openAppWhenRun: Bool = true

    @Parameter(title: "Request",
               requestValueDialog: "What would you like Jarvis to do?")
    var request: String

    @MainActor
    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = await JarvisSession.shared.ask(request)
        return .result(dialog: IntentDialog(stringLiteral: answer))
    }
}

/// The morning brief: what today looks like, unprompted.
///
/// Meant to be driven by a Shortcuts automation — "when my alarm is
/// stopped", or "when Sleep Focus ends" — because iOS gives no app a
/// reliable "the user just woke up" signal, and those two automations are
/// the closest honest substitute. The user creates them; see the README.
struct MorningBriefIntent: AppIntent {
    static var title: LocalizedStringResource = "Jarvis morning brief"
    static var description = IntentDescription(
        "Ask Jarvis what today looks like.")
    static var openAppWhenRun: Bool = true

    @MainActor
    func perform() async throws -> some IntentResult & ProvidesDialog {
        let answer = await JarvisSession.shared.ask(
            "Give me my brief for today: what is on my calendar, what is due, "
            + "and anything I should know before I start.")
        return .result(dialog: IntentDialog(stringLiteral: answer))
    }
}

/// Stop everything, now.
///
/// The kill switch deserves its own intent precisely because it must work
/// when the main path is the problem: it takes no parameter, needs no
/// dictation, and can be bound to a Back Tap so halting Jarvis is two
/// knuckles on the back of the phone.
struct HaltJarvisIntent: AppIntent {
    static var title: LocalizedStringResource = "Halt Jarvis"
    static var description = IntentDescription(
        "Stop Jarvis and revoke tool access until you resume it.")

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let ok = await JarvisSession.shared.halt()
        return .result(dialog: IntentDialog(stringLiteral:
            ok ? "Jarvis halted." : "Could not reach the Mac."))
    }
}

/// Phrases Siri understands without the user writing a shortcut.
///
/// `.applicationName` is required in every phrase by App Intents, so these
/// read "Ask Jarvis…" rather than the bare "Jarvis" Rithish pictured. The
/// bare word is exactly what a Vocal Shortcut provides, which is why the
/// setup guide walks through creating one.
struct JarvisShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: AskJarvisIntent(),
            phrases: [
                "Ask \(.applicationName)",
                "Talk to \(.applicationName)",
                "\(.applicationName), take a note",
            ],
            shortTitle: "Ask Jarvis",
            systemImageName: "waveform.circle")

        AppShortcut(
            intent: MorningBriefIntent(),
            phrases: ["\(.applicationName) brief", "My \(.applicationName) brief"],
            shortTitle: "Morning brief",
            systemImageName: "sun.horizon")

        AppShortcut(
            intent: HaltJarvisIntent(),
            phrases: ["Halt \(.applicationName)", "Stop \(.applicationName)"],
            shortTitle: "Halt",
            systemImageName: "stop.circle")
    }
}
