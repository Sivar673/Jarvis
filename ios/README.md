# Jarvis on the phone

A native iOS app, because the web app cannot do the things you asked for.
This file says which things, and why, so the gap between "built" and
"working on your phone" is written down rather than discovered.

## Build it

```bash
brew install xcodegen
cd ios && xcodegen && open Jarvis.xcodeproj
```

Then set your own team under Signing & Capabilities and run it on the phone.
A free Apple ID works; the build expires after seven days and is
re-installed by running it again.

**None of this has been run.** Xcode 16.4 and the iOS 18.5 SDK are on the
Mac, but no simulator runtime is installed, so every Swift file here has
been type-checked against the iOS SDK and none has been executed. The
frame parser is the exception: it was compiled for macOS and run against
real SSE frames captured from `jarvis web`, and it maps all of them.

## What each ask needs, honestly

| What you asked for | Where it stands |
|---|---|
| Siri-style blob that appears and talks | **Built.** `ArcCoreView` — the same six states as the web HUD, overlay and website. |
| Talk through AirPods, phone in pocket | **Built.** `.spokenAudio` + `.duckOthers` + `allowBluetoothA2DP`, and the `audio` background mode, so music ducks rather than stops. |
| Say "Jarvis" hands-free | **Yours to enable.** Settings → Accessibility → Vocal Shortcuts → add "Jarvis" → Ask Jarvis. No app can register a hotword for itself. |
| Action button / Back Tap / Control Center / Lock Screen | **Yours to bind.** All of them target an App Intent, and the three intents are built. Back Tap → Halt Jarvis is worth doing first. |
| Morning brief on waking | **Half.** `MorningBriefIntent` exists; iOS gives no app a "user woke up" signal, so it runs from a Shortcuts automation on *alarm stopped* or *Sleep Focus ends*. You create those. |
| CarPlay | **Blocked on Apple.** A CarPlay app needs an entitlement granted per app and only for allowed categories (navigation, audio, communication, EV charging, parking, driving task). A general assistant fits none cleanly; "driving task" is the only plausible request. Meanwhile Siri running `AskJarvisIntent` already works in CarPlay, which is most of the value and needs nothing from Apple. |
| Apple Watch quick replies | **Not started.** Needs a watchOS target; the client and intents are reusable as-is. |
| Pull context from the phone | **Partly possible, and the ceiling is low.** iOS exposes location, camera, mic, photos *you pick*, and HealthKit *with consent*. It does not expose messages, call history, app usage, or files outside the app sandbox — to any app, not just this one. |

## Background listening

There is none, and there will not be. iOS does not grant an app a
permanently open microphone; a build that tried would be rejected and would
flatten the battery before it was. Hands-free "Jarvis" goes through Siri's
own wake path — that is what the Vocal Shortcut is for.

## What the phone is

A terminal. Every turn runs on the Mac, against the Mac's broker, audit
chain and policy. The phone holds no profile, no index and no model key,
and decides nothing about what is allowed.

That is deliberate. A second place where permission is decided is a second
place to get it wrong, and the broker's entire claim is that there is one.

The pairing token lives in the Keychain, not `UserDefaults` — it is
bearer-equivalent, and `UserDefaults` is a plist that lands in backups in
the clear. It is marked `ThisDeviceOnly` and not synchronised to iCloud.

## Pairing

```bash
jarvis web --host 0.0.0.0
```

Open the printed link on the phone, or paste it into the pairing screen.
The app also accepts `jarvis://pair?url=…&token=…`.

Away from your own network, put the Mac behind Tailscale rather than
forwarding a port. The token is a shared secret, not a device identity:
whoever holds the link has the access you do.
