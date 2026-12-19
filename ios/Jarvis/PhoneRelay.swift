//  PhoneRelay.swift — the phone answering for the watch.
//
//  Tailscale has no watchOS app. A watch away from home Wi-Fi cannot reach
//  a tailnet address at all, so the phone — which does have Tailscale —
//  makes the request on its behalf and passes the answer back.
//
//  It also hands the watch its pairing. Typing a URL and a token on a watch
//  is not a thing anyone should have to do, and `updateApplicationContext`
//  survives both apps being closed, so the watch is paired the moment the
//  phone is.

import Foundation
import WatchConnectivity

@MainActor
final class PhoneRelay: NSObject {
    static let shared = PhoneRelay()

    private var link: WCSession?

    /// Is there a watch with the app on it?
    ///
    /// Both halves matter: a paired watch without the app installed is the
    /// state the setup guide must distinguish from having no watch at all.
    var watchAppInstalled: Bool {
        guard let link else { return false }
        return link.isPaired && link.isWatchAppInstalled
    }

    func start() {
        guard WCSession.isSupported() else { return }
        let session = WCSession.default
        session.delegate = self
        session.activate()
        link = session
    }

    /// Tell the watch to forget the Mac.
    ///
    /// Unpairing the phone that does not unpair the watch would leave a
    /// token live on a device the user believes they have disconnected.
    func clearPairing() {
        guard let link, link.isPaired, link.isWatchAppInstalled else { return }
        try? link.updateApplicationContext(["url": "", "token": ""])
    }

    /// Push the current pairing to the watch.
    ///
    /// Called after pairing rather than on a timer: application context is
    /// last-value-wins and survives both apps being closed, so one write at
    /// the moment it changes is enough.
    func sharePairing(_ pairing: Pairing) {
        guard let link, link.isPaired, link.isWatchAppInstalled else { return }
        try? link.updateApplicationContext([
            "url": pairing.baseURL.absoluteString,
            "token": pairing.token,
        ])
    }
}

extension PhoneRelay: WCSessionDelegate {
    nonisolated func session(_ session: WCSession,
                             activationDidCompleteWith state: WCSessionActivationState,
                             error: Error?) {}

    nonisolated func sessionDidBecomeInactive(_ session: WCSession) {}

    nonisolated func sessionDidDeactivate(_ session: WCSession) {
        session.activate()
    }

    nonisolated func session(_ session: WCSession,
                             didReceiveMessage message: [String: Any],
                             replyHandler: @escaping ([String: Any]) -> Void) {
        if message["halt"] != nil {
            Task { @MainActor in
                _ = await JarvisSession.shared.halt()
                replyHandler(["ok": true])
            }
            return
        }

        guard let question = message["ask"] as? String else {
            replyHandler(["error": "unrecognised request"])
            return
        }

        Task { @MainActor in
            guard JarvisSession.shared.pairing != nil else {
                replyHandler(["error": "iPhone isn't paired to your Mac yet"])
                return
            }
            // The watch waits on this reply, so it gets the finished answer
            // rather than a stream: there is nothing on a watch that would
            // benefit from token-by-token delivery, and a partial answer
            // left behind by a dropped connection would be worse than none.
            let answer = await JarvisSession.shared.ask(question)
            replyHandler(answer.isEmpty ? ["error": "no answer"]
                                        : ["answer": answer])
        }
    }
}
