//  JarvisSession.swift
//  The one piece of state the app has, and the speaking.
//
//  Shared because App Intents and the UI must see the same conversation: a
//  Siri-triggered turn and a tapped turn that disagreed about whether Jarvis
//  was listening would produce two cores doing different things on one
//  screen.

import AVFoundation
import Foundation
import Observation

@MainActor
@Observable
final class JarvisSession {
    static let shared = JarvisSession()

    private(set) var state: ArcState = .idle
    private(set) var spoken: String = ""
    private(set) var amplitude: Double = 0
    private(set) var transcript: [Exchange] = []
    var pairing: Pairing? = Pairing.load()

    struct Exchange: Identifiable, Equatable {
        let id = UUID()
        let mine: Bool
        let text: String
    }

    private let speech = AVSpeechSynthesizer()

    var isPaired: Bool { pairing != nil }

    // -- what the setup guide can actually check --------------------------

    /// Is the Mac answering right now?
    ///
    /// Refreshed by `refreshSetupState()` rather than computed, because a
    /// SwiftUI body must not start a network request: it is re-evaluated
    /// whenever anything observable changes, which would mean a request
    /// per redraw.
    private(set) var macReachable = false

    /// Has the user granted the microphone?
    ///
    /// Read from AVAudioApplication rather than remembered, so revoking it
    /// in Settings shows up here. It does not prompt.
    var microphoneAllowed: Bool {
        AVAudioApplication.shared.recordPermission == .granted
    }

    /// Is the watch app installed?
    var watchInstalled: Bool { PhoneRelay.shared.watchAppInstalled }

    func refreshSetupState() async {
        guard let pairing else {
            macReachable = false
            return
        }
        macReachable = await JarvisClient(pairing: pairing).reachable()
    }

    func pair(with link: URL) -> Bool {
        guard let found = Pairing.from(link: link) else { return false }
        found.save()
        pairing = found
        // The watch is paired the moment the phone is. Typing a URL and a
        // token on a watch is not something anyone should have to do, and
        // application context survives both apps being closed, so one push
        // here is enough.
        PhoneRelay.shared.sharePairing(found)
        return true
    }

    func unpair() {
        Pairing.forget()
        pairing = nil
        PhoneRelay.shared.clearPairing()
    }

    /// Run one turn and return what to say. Used by the UI and the intents.
    @discardableResult
    func ask(_ message: String) async -> String {
        guard let pairing else {
            state = .killSwitch
            spoken = "Not paired with a Mac yet."
            return spoken
        }

        transcript.append(Exchange(mine: true, text: message))
        state = .thinking
        spoken = ""

        var answer = ""
        let client = JarvisClient(pairing: pairing)
        do {
            for try await event in await client.send(message) {
                switch event {
                case .state(let next):
                    state = next
                case .text(let piece):
                    answer += piece
                    spoken = answer
                case .tool(let name):
                    state = .executing
                    spoken = "Running \(name)…"
                case .approvalNeeded(let tool):
                    state = .awaitingApproval
                    spoken = "\(tool) needs your approval on the Mac."
                case .finished(let reply):
                    answer = reply
                    spoken = reply
                case .failed(let why):
                    state = .killSwitch
                    spoken = why
                    answer = why
                }
            }
        } catch {
            state = .killSwitch
            answer = error.localizedDescription
            spoken = answer
        }

        if state != .killSwitch && state != .awaitingApproval {
            state = .idle
        }
        if !answer.isEmpty {
            transcript.append(Exchange(mine: false, text: answer))
            say(answer)
        }
        return answer.isEmpty ? "Jarvis had nothing to say." : answer
    }

    func halt() async -> Bool {
        guard let pairing else { return false }
        var request = URLRequest(
            url: pairing.baseURL.appendingPathComponent("api/killswitch"))
        request.httpMethod = "POST"
        request.setValue("Bearer \(pairing.token)",
                         forHTTPHeaderField: "Authorization")
        request.timeoutInterval = 8
        guard let (_, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse, http.statusCode < 400
        else { return false }
        state = .killSwitch
        spoken = "Halted."
        return true
    }

    /// Speak the answer, and route it so AirPods get it.
    ///
    /// `.spokenAudio` with `.duckOthers` is what makes this usable with the
    /// phone in a pocket: music drops rather than stops, and comes back on
    /// its own. `.allowBluetoothA2DP` is what sends it to the earbuds
    /// instead of the phone's speaker.
    private func say(_ text: String) {
        let session = AVAudioSession.sharedInstance()
        try? session.setCategory(.playback, mode: .spokenAudio,
                                 options: [.duckOthers, .allowBluetoothA2DP])
        try? session.setActive(true, options: [])

        let utterance = AVSpeechUtterance(string: text)
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate
        speech.speak(utterance)
    }

    func stopSpeaking() {
        speech.stopSpeaking(at: .immediate)
    }
}
