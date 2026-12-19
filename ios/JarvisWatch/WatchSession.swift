//  WatchSession.swift
//
//  Two ways to reach the Mac, and the reason there are two.
//
//  The watch can make its own HTTP requests, and on the home network that
//  is the fastest path — one hop, no phone involved. But the private link
//  is Tailscale, and **Tailscale has no watchOS app**. A watch away from
//  the home network cannot reach a tailnet address at all, and a watch that
//  only knew the direct path would simply fail outdoors.
//
//  So the phone is the other path. WatchConnectivity wakes the iPhone app
//  in the background, the phone makes the request over whatever network it
//  has — tailnet included — and sends the answer back. Slower, and it needs
//  the phone in range, but it works where the direct path cannot.
//
//  Direct first with a short deadline, phone second. Not the reverse: on
//  Wi-Fi the direct path answers in a fraction of the time it takes to wake
//  an app on another device.

import Foundation
import Observation
import WatchConnectivity

@MainActor
@Observable
final class WatchSession: NSObject {
    static let shared = WatchSession()

    var state: ArcState = .idle
    var answer: String = ""
    var trouble: String = ""

    /// Pairing arrives from the phone rather than being typed on a watch.
    private(set) var pairing: Pairing?

    /// How long to give the direct path before asking the phone.
    ///
    /// Short on purpose. This is not "has the Mac answered" — it is "is the
    /// Mac on the same network as this watch", and on a LAN that is
    /// resolved in well under a second.
    private let directDeadline: TimeInterval = 2.5

    private var link: WCSession?

    override init() {
        super.init()
        if WCSession.isSupported() {
            let session = WCSession.default
            session.delegate = self
            session.activate()
            link = session
            adopt(session.receivedApplicationContext)
        }
        if let stored = Pairing.load() { pairing = stored }
    }

    // -- asking ------------------------------------------------------------

    func ask(_ text: String) async {
        let question = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !question.isEmpty else { return }

        answer = ""
        trouble = ""
        state = .thinking

        if let pairing, await reachableDirectly(pairing) {
            await askDirectly(question, pairing: pairing)
            return
        }
        await askViaPhone(question)
    }

    private func reachableDirectly(_ pairing: Pairing) async -> Bool {
        let client = JarvisClient(pairing: pairing)
        return await client.reachable(timeout: directDeadline)
    }

    private func askDirectly(_ question: String, pairing: Pairing) async {
        let client = JarvisClient(pairing: pairing)
        do {
            var spoken = ""
            for try await event in await client.send(question) {
                switch event {
                case .state(let reported):
                    state = reported
                case .text(let piece):
                    spoken += piece
                    answer = spoken
                case .tool:
                    state = .executing
                case .finished(let whole):
                    if !whole.isEmpty { answer = whole }
                    state = .idle
                case .approvalNeeded(let tool):
                    // A watch is the wrong place to approve anything. It
                    // says where the decision is waiting and stops.
                    trouble = "Waiting for your approval on the Mac: \(tool)"
                    state = .awaitingApproval
                case .failed(let why):
                    trouble = why
                    state = .killSwitch
                }
            }
            if state != .awaitingApproval { state = .idle }
        } catch {
            await askViaPhone(question)
        }
    }

    private func askViaPhone(_ question: String) async {
        guard let link, link.isReachable else {
            trouble = pairing == nil
                ? "Not paired yet. Open Jarvis on your iPhone."
                : "Can't reach your Mac or your iPhone."
            state = .killSwitch
            return
        }

        state = .executing
        await withCheckedContinuation { (keep: CheckedContinuation<Void, Never>) in
            var resumed = false
            let finish = {
                if !resumed { resumed = true; keep.resume() }
            }
            link.sendMessage(["ask": question]) { reply in
                Task { @MainActor in
                    if let text = reply["answer"] as? String {
                        self.answer = text
                        self.state = .idle
                    } else if let why = reply["error"] as? String {
                        self.trouble = why
                        self.state = .killSwitch
                    }
                    finish()
                }
            } errorHandler: { error in
                Task { @MainActor in
                    self.trouble = error.localizedDescription
                    self.state = .killSwitch
                    finish()
                }
            }
        }
    }

    func halt() async {
        state = .idle
        answer = ""
        trouble = ""
        if let pairing {
            let client = JarvisClient(pairing: pairing)
            try? await client.halt()
        } else if let link, link.isReachable {
            link.sendMessage(["halt": true], replyHandler: nil,
                             errorHandler: nil)
        }
    }

    // -- pairing from the phone --------------------------------------------

    fileprivate func adopt(_ context: [String: Any]) {
        guard let text = context["url"] as? String,
              let token = context["token"] as? String else { return }

        // An empty URL is the phone saying it has unpaired. Without this
        // branch the guard below rejects it and the watch quietly keeps a
        // token for a Mac the user believes they have disconnected —
        // which is the exact thing `clearPairing` exists to prevent.
        if text.isEmpty {
            Pairing.forget()
            Task { @MainActor in self.pairing = nil }
            return
        }

        guard let url = URL(string: text) else { return }
        let fresh = Pairing(baseURL: url, token: token)
        fresh.save()
        Task { @MainActor in self.pairing = fresh }
    }
}

extension WatchSession: WCSessionDelegate {
    nonisolated func session(_ session: WCSession,
                             activationDidCompleteWith state: WCSessionActivationState,
                             error: Error?) {
        Task { @MainActor in self.adopt(session.receivedApplicationContext) }
    }

    nonisolated func session(_ session: WCSession,
                             didReceiveApplicationContext context: [String: Any]) {
        Task { @MainActor in self.adopt(context) }
    }
}
