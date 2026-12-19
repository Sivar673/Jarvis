//  WatchApp.swift — Jarvis on the wrist.
//
//  Scope, stated plainly: this is for asking and hearing back. It does not
//  approve anything. A confirm-tier action arriving on a watch would be a
//  decision made on a two-inch screen, usually glanced at while walking,
//  about something like sending mail or running a shell command — and the
//  broker's whole design is that those decisions are made deliberately.
//  The watch says where the decision is waiting and stops.

import SwiftUI

@main
struct JarvisWatchApp: App {
    var body: some Scene {
        WindowGroup { WatchRootView() }
    }
}

struct WatchRootView: View {
    @State private var session = WatchSession.shared
    @State private var typed = ""

    var body: some View {
        ScrollView {
            VStack(spacing: 10) {
                ArcCoreView(state: session.state, amplitude: 0)
                    .frame(width: 92, height: 92)

                // watchOS turns a text field into dictation, scribble and
                // the keyboard without any work here: the system picks the
                // input, which is why there is no microphone button.
                TextField("Ask Jarvis", text: $typed)
                    .onSubmit {
                        let question = typed
                        typed = ""
                        Task { await session.ask(question) }
                    }

                if !session.answer.isEmpty {
                    Text(session.answer)
                        .font(.footnote)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }

                if !session.trouble.isEmpty {
                    Text(session.trouble)
                        .font(.footnote)
                        .foregroundStyle(Color(red: 1.0, green: 0.23, blue: 0.31))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }

                if session.state != .idle {
                    Button("Stop") { Task { await session.halt() } }
                        .tint(Color(red: 1.0, green: 0.23, blue: 0.31))
                }
            }
            .padding(.horizontal, 4)
        }
        .background(Color(red: 0.012, green: 0.027, blue: 0.051))
    }
}
