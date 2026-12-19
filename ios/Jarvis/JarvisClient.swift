//  JarvisClient.swift
//  Talking to the Mac, and nothing else.
//
//  The phone is a terminal, not a brain. Every turn runs on the Mac, against
//  the Mac's broker, its audit chain and its policy — the phone holds no
//  profile, no index, no key to any model provider, and makes no decision
//  about what is allowed. If the phone is lost, nothing on it is worth
//  anything beyond the pairing token, which can be revoked by restarting the
//  server.
//
//  That is a deliberate shape rather than a staging post. A second place
//  where permission is decided is a second place to get it wrong, and the
//  broker's whole claim is that there is exactly one.

import Foundation

/// Where the Mac is, and the secret that proves we may talk to it.
///
/// Stored in the Keychain rather than `UserDefaults`: the token is
/// bearer-equivalent — whoever holds it has the access Rithish has — and
/// `UserDefaults` is a plist that lands in backups in the clear.
struct Pairing: Sendable, Equatable {
    var baseURL: URL
    var token: String

    private static let service = "com.jarvis.pairing"
    private static let account = "default"

    static func load() -> Pairing? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
        ]
        var item: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data,
              let text = String(data: data, encoding: .utf8) else { return nil }

        // "<url>\n<token>": two fields, one secret, no JSON to go wrong.
        let parts = text.split(separator: "\n", maxSplits: 1)
        guard parts.count == 2, let url = URL(string: String(parts[0])) else {
            return nil
        }
        return Pairing(baseURL: url, token: String(parts[1]))
    }

    func save() {
        let blob = Data("\(baseURL.absoluteString)\n\(token)".utf8)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: Self.service,
            kSecAttrAccount as String: Self.account,
        ]
        SecItemDelete(query as CFDictionary)
        var insert = query
        insert[kSecValueData as String] = blob
        // Not synchronised to iCloud, and unavailable until the phone has
        // been unlocked once since boot: a token that reaches Apple's
        // servers or survives on a locked phone is a token in more places
        // than the user agreed to.
        insert[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(insert as CFDictionary, nil)
    }

    static func forget() {
        SecItemDelete([
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ] as CFDictionary)
    }

    /// Reads a pairing link: `jarvis://pair?url=…&token=…`, or the plain
    /// `http://…?token=…` the server already prints.
    static func from(link: URL) -> Pairing? {
        guard let parts = URLComponents(url: link, resolvingAgainstBaseURL: false)
        else { return nil }
        let items = parts.queryItems ?? []
        guard let token = items.first(where: { $0.name == "token" })?.value,
              !token.isEmpty else { return nil }

        if let raw = items.first(where: { $0.name == "url" })?.value,
           let url = URL(string: raw) {
            return Pairing(baseURL: url, token: token)
        }
        var base = parts
        base.queryItems = nil
        base.path = ""
        guard base.scheme == "http" || base.scheme == "https",
              let url = base.url else { return nil }
        return Pairing(baseURL: url, token: token)
    }
}

enum JarvisError: LocalizedError {
    case notPaired
    case http(Int)
    case transport

    var errorDescription: String? {
        switch self {
        case .notPaired: return "Not paired with a Mac yet."
        case .http(let code): return "The Mac answered with HTTP \(code)."
        case .transport: return "Could not reach the Mac."
        }
    }
}

/// One turn's worth of what the Mac is doing.
enum TurnEvent: Sendable, Equatable {
    case state(ArcState)
    case text(String)
    case tool(String)
    case approvalNeeded(tool: String)
    case finished(String)
    case failed(String)
}

actor JarvisClient {
    private let pairing: Pairing
    private let session: URLSession

    init(pairing: Pairing) {
        self.pairing = pairing
        let config = URLSessionConfiguration.ephemeral
        // A long read timeout: a turn that calls tools is slow by nature,
        // and the default would cut off exactly the turns worth waiting for.
        config.timeoutIntervalForRequest = 300
        config.waitsForConnectivity = true
        self.session = URLSession(configuration: config)
    }

    /// Streams one turn. The phone renders; the Mac decides.
    func send(_ message: String) -> AsyncThrowingStream<TurnEvent, Error> {
        AsyncThrowingStream { continuation in
            Task {
                do {
                    var request = URLRequest(
                        url: pairing.baseURL.appendingPathComponent("api/chat"))
                    request.httpMethod = "POST"
                    request.setValue("application/json",
                                     forHTTPHeaderField: "Content-Type")
                    request.setValue("Bearer \(pairing.token)",
                                     forHTTPHeaderField: "Authorization")
                    request.httpBody = try JSONEncoder().encode(["message": message])

                    let (bytes, response) = try await session.bytes(for: request)
                    if let http = response as? HTTPURLResponse,
                       http.statusCode >= 400 {
                        throw JarvisError.http(http.statusCode)
                    }

                    continuation.yield(.state(.thinking))
                    for try await line in bytes.lines {
                        guard line.hasPrefix("data:") else { continue }
                        let payload = line.dropFirst(5)
                            .trimmingCharacters(in: .whitespaces)
                        guard let data = payload.data(using: .utf8),
                              let frame = try? JSONSerialization.jsonObject(
                                  with: data) as? [String: Any]
                        else { continue }
                        for event in Self.events(from: frame) {
                            continuation.yield(event)
                        }
                    }
                    continuation.finish()
                } catch {
                    continuation.yield(.failed(error.localizedDescription))
                    continuation.finish(throwing: error)
                }
            }
        }
    }

    /// Maps the server's frames onto what the core should show.
    ///
    /// Written against `web/app.py` rather than from memory, because every
    /// field here was wrong on the first attempt: chunks carry `text`, not
    /// `chunk`; tool activity arrives as a `step` with a `kind` of
    /// `tool_start`, not a `tool` field; and an approval is reported on the
    /// *final* frame as `pending_approval`, not mid-stream.
    ///
    /// Unknown frames are ignored rather than rejected: the Mac is upgraded
    /// independently of the phone, and a new event kind must not stop an
    /// older app mid-turn.
    static func events(from frame: [String: Any]) -> [TurnEvent] {
        // A `step` frame: what the model is doing between tokens.
        if let kind = frame["kind"] as? String {
            let name = frame["name"] as? String ?? ""
            switch kind {
            case "tool_start":
                return [.state(.executing), .tool(name)]
            case "round_start":
                return [.state(.thinking)]
            default:
                return []
            }
        }

        // The final frame.
        if let pending = frame["pending_approval"] as? [String: Any] {
            let tool = pending["tool"] as? String ?? "an action"
            return [.state(.awaitingApproval), .approvalNeeded(tool: tool)]
        }
        if let error = frame["error"] as? String, !error.isEmpty {
            return [.state(.killSwitch), .failed(error)]
        }
        if let reply = frame["reply"] as? String {
            return [.finished(reply)]
        }

        // A token.
        if let text = frame["text"] as? String, !text.isEmpty {
            return [.text(text)]
        }
        return []
    }

    /// Is the Mac answering?
    ///
    /// The timeout is a parameter because the two callers ask different
    /// questions. The phone asks "is my Mac up" and can wait. The watch
    /// asks "is my Mac on *this* network, or must I wake the phone and go
    /// the long way" — which a LAN settles in well under a second, and
    /// where waiting five seconds to learn the answer is no would cost
    /// more than the detour.
    func reachable(timeout: TimeInterval = 5) async -> Bool {
        var request = URLRequest(
            url: pairing.baseURL.appendingPathComponent("api/status"))
        request.setValue("Bearer \(pairing.token)",
                         forHTTPHeaderField: "Authorization")
        request.timeoutInterval = timeout
        guard let (_, response) = try? await session.data(for: request),
              let http = response as? HTTPURLResponse else { return false }
        return http.statusCode < 400
    }

    /// Stop everything, now.
    ///
    /// On the client rather than on one platform's session object: every
    /// surface needs it, and the kill switch is the last thing that should
    /// depend on which device you happen to be holding.
    func halt() async throws {
        var request = URLRequest(
            url: pairing.baseURL.appendingPathComponent("api/killswitch"))
        request.httpMethod = "POST"
        request.setValue("Bearer \(pairing.token)",
                         forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data("{\"engaged\": true}".utf8)
        request.timeoutInterval = 10
        _ = try await session.data(for: request)
    }
}
