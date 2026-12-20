//  JarvisApp.swift
//  The app shell: pair, then the blob.

import SwiftUI

@main
struct JarvisApp: App {
    @State private var session = JarvisSession.shared

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(session)
                .preferredColorScheme(.dark)
                // `jarvis://pair?url=…&token=…` — tapping the link the Mac
                // prints is the whole of setup.
                .onOpenURL { url in _ = session.pair(with: url) }
                // Start the watch link. A relay nobody starts is the same
                // dead code as a router nobody calls.
                .task {
                    PhoneRelay.shared.start()
                    if let pairing = session.pairing {
                        PhoneRelay.shared.sharePairing(pairing)
                    }
                }
        }
    }
}

struct RootView: View {
    @Environment(JarvisSession.self) private var session
    @State private var showingSetup = false

    var body: some View {
        Group {
            if session.isPaired {
                ConversationView()
                    .overlay(alignment: .topTrailing) {
                        Button { showingSetup = true } label: {
                            Image(systemName: "checklist")
                                .font(.title3)
                                .foregroundStyle(.white.opacity(0.55))
                                .padding(14)
                        }
                        .accessibilityLabel("Setup")
                    }
            } else {
                PairingView()
            }
        }
        .sheet(isPresented: $showingSetup) {
            NavigationStack {
                SetupGuideView()
                    .navigationTitle("Jarvis")
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) {
                            Button("Done") { showingSetup = false }
                        }
                    }
            }
            // Fresh every time it opens: "is the Mac answering" is only
            // worth showing if it was asked just now.
            .task { await session.refreshSetupState() }
        }
    }
}

struct ConversationView: View {
    @Environment(JarvisSession.self) private var session
    @State private var draft = ""

    var body: some View {
        VStack(spacing: 0) {
            ArcBlobView(state: session.state,
                        amplitude: session.amplitude,
                        spoken: session.spoken)

            HStack(spacing: 10) {
                TextField("Ask Jarvis", text: $draft)
                    .textFieldStyle(.plain)
                    .padding(12)
                    .background(Color.white.opacity(0.06))
                    .foregroundStyle(.white)
                    .onSubmit(send)

                Button(action: send) {
                    Image(systemName: "arrow.up.circle.fill").font(.title2)
                }
                .disabled(draft.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            .padding(14)
            .background(Color(red: 0.012, green: 0.027, blue: 0.051))
        }
        .background(Color(red: 0.012, green: 0.027, blue: 0.051))
        .ignoresSafeArea(.container, edges: .top)
    }

    private func send() {
        let message = draft.trimmingCharacters(in: .whitespaces)
        guard !message.isEmpty else { return }
        draft = ""
        Task { await session.ask(message) }
    }
}

struct PairingView: View {
    @Environment(JarvisSession.self) private var session
    @State private var typed = ""
    @State private var failed = false

    var body: some View {
        VStack(spacing: 22) {
            ArcCoreView(state: .idle).frame(width: 110, height: 110)

            Text("Pair with your Mac")
                .font(.system(.title2, design: .rounded)).foregroundStyle(.white)

            Text("Run `jarvis web --host 0.0.0.0` on your Mac and open the "
                 + "link it prints, or paste it below.")
                .font(.footnote).foregroundStyle(.white.opacity(0.6))
                .multilineTextAlignment(.center).padding(.horizontal, 32)

            TextField("http://…?token=…", text: $typed)
                .textFieldStyle(.plain)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .padding(12)
                .background(Color.white.opacity(0.06))
                .foregroundStyle(.white)
                .padding(.horizontal, 24)

            Button("Pair") {
                guard let url = URL(string: typed.trimmingCharacters(in: .whitespaces)),
                      session.pair(with: url) else { failed = true; return }
                failed = false
            }
            .buttonStyle(.borderedProminent)
            // Arc cyan, the same value ArcCoreView uses for its idle core
            // and the crimson below uses for failure. Left to itself
            // `.borderedProminent` renders iOS system blue, which was the
            // only element on the screen not following the palette.
            // Near-white text on a colour this light fails contrast, so the
            // label goes dark rather than inheriting white.
            .tint(Color(red: 0.220, green: 0.878, blue: 1.0))
            .foregroundStyle(Color(red: 0.012, green: 0.027, blue: 0.051))

            if failed {
                Text("That link did not contain a token.")
                    .font(.footnote)
                    .foregroundStyle(Color(red: 1, green: 0.231, blue: 0.306))
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(red: 0.012, green: 0.027, blue: 0.051))
    }
}
