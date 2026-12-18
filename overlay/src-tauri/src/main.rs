//! The overlay's native half: socket, panel behaviour, hotkey.
//!
//! Three jobs, and deliberately no fourth:
//!
//!   1. Hold the unix-socket connection to the broker and forward events into
//!      the webview.
//!   2. Make the window a panel that never takes keyboard focus.
//!   3. Turn a global hotkey into a `wake_requested` event.
//!
//! What it does **not** do is decide anything. There is no policy here, no
//! cached approval state, no idea what a tier means. Every decision belongs to
//! the broker, and the whole point of the overlay is that it can be rewritten
//! or replaced without touching anything that matters.
//!
//! ## Why a unix socket and not a WebSocket
//!
//! A WebSocket means a listening TCP port. Anything on the machine can reach
//! it, and a misconfigured bind reaches the network. The unix socket is `0600`
//! and the broker checks the peer uid — controls that a TCP listener would
//! simply discard. The webview never speaks to the broker directly; it talks
//! to this process over Tauri's IPC, and this process talks to the socket.
//!
//! ## Why the panel must not activate
//!
//! The overlay appears while you are typing in another application. If it
//! takes key focus, it eats the keystroke you were in the middle of and moves
//! your cursor out of your editor. `NSWindowStyleMaskNonactivatingPanel` plus
//! `NSApplicationActivationPolicyAccessory` means it can be shown, clicked and
//! dismissed without ever becoming the active application.
//!
//! The cost is real and worth stating: a non-activating panel cannot receive
//! ordinary key events, so **the Esc-to-dismiss binding is a global shortcut,
//! not a keypress the window sees**, and typed approval goes through a field
//! that is focused only on an explicit click.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
#[cfg(unix)]
use std::os::unix::net::UnixStream;
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_global_shortcut::GlobalShortcutExt;

#[derive(Clone, Serialize)]
struct Wire(serde_json::Value);

/// How the overlay reaches the broker.
///
/// A unix socket where there is one, TCP on loopback where there is not.
/// That is not a cosmetic difference and it should not be read as one: the
/// unix socket is `0600`, so the kernel refuses any other uid before a byte
/// is read, and a loopback TCP port is reachable by **every process running
/// on the machine**. The Windows path therefore leans entirely on the
/// handshake rather than on the transport, which is the same gap Phase 5's
/// device identity exists to close and has not closed yet.
///
/// Selected by the shape of the address — `host:port` is TCP, anything else
/// is a path — so one environment variable configures both.
enum BrokerStream {
    #[cfg(unix)]
    Unix(UnixStream),
    Tcp(TcpStream),
}

impl BrokerStream {
    fn connect(address: &str) -> std::io::Result<Self> {
        if let Some((host, port)) = address.rsplit_once(':') {
            if port.chars().all(|c| c.is_ascii_digit()) && !port.is_empty() {
                return Ok(Self::Tcp(TcpStream::connect((host, port.parse::<u16>()
                    .map_err(|_| std::io::Error::new(
                        std::io::ErrorKind::InvalidInput, "bad port"))?))?));
            }
        }
        #[cfg(unix)]
        {
            return Ok(Self::Unix(UnixStream::connect(address)?));
        }
        #[cfg(not(unix))]
        {
            Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "this platform has no unix sockets; set JARVIS_BROKER_SOCKET \
                 to host:port",
            ))
        }
    }

    fn try_clone(&self) -> std::io::Result<Self> {
        match self {
            #[cfg(unix)]
            Self::Unix(stream) => Ok(Self::Unix(stream.try_clone()?)),
            Self::Tcp(stream) => Ok(Self::Tcp(stream.try_clone()?)),
        }
    }
}

impl Read for BrokerStream {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        match self {
            #[cfg(unix)]
            Self::Unix(stream) => stream.read(buffer),
            Self::Tcp(stream) => stream.read(buffer),
        }
    }
}

impl Write for BrokerStream {
    fn write(&mut self, buffer: &[u8]) -> std::io::Result<usize> {
        match self {
            #[cfg(unix)]
            Self::Unix(stream) => stream.write(buffer),
            Self::Tcp(stream) => stream.write(buffer),
        }
    }

    fn flush(&mut self) -> std::io::Result<()> {
        match self {
            #[cfg(unix)]
            Self::Unix(stream) => stream.flush(),
            Self::Tcp(stream) => stream.flush(),
        }
    }
}

/// The connection to the broker. One writer, guarded; the reader owns its half.
struct Broker {
    writer: Mutex<BrokerStream>,
}

impl Broker {
    fn connect(path: &str) -> std::io::Result<(Arc<Self>, BrokerStream)> {
        let stream = BrokerStream::connect(path)?;
        let reader = stream.try_clone()?;
        Ok((
            Arc::new(Self {
                writer: Mutex::new(stream),
            }),
            reader,
        ))
    }

    fn call(&self, method: &str, params: serde_json::Value) -> std::io::Result<()> {
        let frame = serde_json::json!({ "method": method, "params": params });
        let mut writer = self.writer.lock().unwrap();
        writeln!(writer, "{}", frame)?;
        writer.flush()
    }
}

/// Forward every broker event straight into the webview, untouched.
///
/// No filtering and no reshaping. If this function started deciding which
/// events matter or rewriting their payloads, the overlay would have become a
/// place where the meaning of an approval can change — which is exactly what
/// the broker-origin rule exists to prevent.
fn pump_events(app: AppHandle, reader: BrokerStream) {
    let reader = BufReader::new(reader);
    for line in reader.lines() {
        let Ok(line) = line else { break };
        let Ok(value) = serde_json::from_str::<serde_json::Value>(&line) else {
            continue;
        };
        if value.get("event").is_some() {
            let _ = app.emit("broker-event", Wire(value));
        }
    }
    let _ = app.emit("broker-disconnected", ());
}

#[derive(Deserialize)]
struct ApproveArgs {
    turn_id: String,
    args_digest: String,
}

/// Approve by digest. The overlay never sends a prompt, only names one.
///
/// The broker looks up the prompt *it* issued for that (turn, digest). An
/// overlay that had been tampered with could send a digest, but it could not
/// invent one that matches an action nobody proposed.
#[tauri::command]
fn approve(
    broker: tauri::State<'_, Arc<Broker>>,
    args: ApproveArgs,
) -> Result<(), String> {
    broker
        .call(
            "approve",
            serde_json::json!({
                "turn_id": args.turn_id,
                "args_digest": args.args_digest,
                "channel": "overlay",
            }),
        )
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn dismiss(window: tauri::Window) -> Result<(), String> {
    // Give Esc back to the rest of the machine the moment the panel goes away.
    let _ = window.app_handle().global_shortcut().unregister(ESCAPE);
    window.hide().map_err(|e| e.to_string())
}

/// Put the panel on screen. The counterpart to `dismiss`, and it was missing.
///
/// The window is created `visible: false` and `window.show()` appeared in
/// exactly one place: the global-shortcut handler. So the panel could only
/// ever be revealed by the user pressing the hotkey — except that no shortcut
/// was ever registered, so that handler never ran either. The window could not
/// be shown by any route at all.
///
/// Meanwhile `approval_pending` rendered a complete approval card, with its
/// arguments and its taint warning, into a window nobody could see. The user
/// was never told they were being asked.
///
/// The renderer always believed otherwise: `show()` in app.js is called from
/// `wake_requested`, `turn_started` *and* `approval_pending`, and all it could
/// do was remove a CSS class from a hidden window's body. The README's
/// approval-channel section describes a panel that "appears over whatever you
/// were working in", and the arming delay exists precisely because it "can
/// appear under your cursor mid-click". None of that could happen.
///
/// This is the same shape as the defect that section already records — the
/// non-activating panel test passed for weeks while the overlay ate keystrokes
/// "because the code *tried*". Source checks confirmed the renderer called
/// `show()`; nothing confirmed a window arrived on screen.
///
/// `show()` does not activate: the app is an Accessory with no Dock icon and
/// the window is `focus: false`, which is what makes it safe to present
/// without stealing the keystroke the user was in the middle of typing.
#[tauri::command]
fn present(window: tauri::Window) -> Result<(), String> {
    window.show().map_err(|e| e.to_string())?;
    // Esc is bound only while the panel is up. A non-activating panel never
    // receives ordinary key events, so Esc has to be a *global* shortcut — and
    // a global Esc held for the life of the process would take Esc away from
    // every other application on the machine. It is grabbed here and released
    // in `dismiss`.
    let _ = window.app_handle().global_shortcut().register(ESCAPE);
    Ok(())
}

/// Ask the voice process to start listening. The hotkey's only job.
///
/// This is the second ingress, and it is deliberately thin: it publishes an
/// event and stops. The voice process treats it exactly as a wake-word
/// detection, so there is one code path and no second one to drift.
fn request_wake(broker: &Broker, source: &str) {
    let _ = broker.call(
        "publish",
        serde_json::json!({
            "kind": "wake_requested",
            "payload": { "source": source },
        }),
    );
}

/// Make the window a genuine non-activating panel.
///
/// ## The part that is not obvious, and that a static check cannot catch
///
/// `NSWindowStyleMaskNonactivatingPanel` is only honoured on an `NSPanel`.
/// Tauri creates an `NSWindow`, and setting the bit on one is not an error —
/// AppKit logs
///
///     NSWindow does not support nonactivating panel styleMask 0x80
///
/// to stderr, drops the bit, and carries on. The window then behaves exactly
/// as before: it takes key focus, eats the keystroke you were mid-way through,
/// and moves your caret out of whatever you were typing in. Every test that
/// greps the source for the constant still passes, because the code *tries*.
///
/// So the window's class is swapped to `NSPanel` first. Then the bit sticks —
/// and it is read back afterwards to confirm, because "I set a flag" and "the
/// flag is set" are different claims and only the second one matters.
#[cfg(target_os = "macos")]
fn make_non_activating(window: &tauri::WebviewWindow) {
    use objc2::msg_send;
    use objc2::runtime::{AnyClass, AnyObject};

    extern "C" {
        fn object_setClass(obj: *mut AnyObject, cls: *const AnyClass) -> *mut AnyObject;
    }

    const NON_ACTIVATING: usize = 1 << 7;
    // CanJoinAllSpaces | FullScreenAuxiliary: the overlay follows you across
    // spaces and appears over full-screen apps instead of switching you out.
    const CAN_JOIN_ALL_SPACES: usize = 1 << 0;
    const FULL_SCREEN_AUXILIARY: usize = 1 << 8;

    let Ok(handle) = window.ns_window() else {
        eprintln!("jarvis-overlay: no NSWindow; the overlay will take focus");
        return;
    };
    let ns_window = handle as *mut AnyObject;

    unsafe {
        if let Some(panel) = AnyClass::get("NSPanel") {
            object_setClass(ns_window, panel);
        } else {
            eprintln!("jarvis-overlay: NSPanel unavailable; overlay will take focus");
            return;
        }

        let current: usize = msg_send![ns_window, styleMask];
        let _: () = msg_send![ns_window, setStyleMask: current | NON_ACTIVATING];
        let _: () = msg_send![ns_window, setFloatingPanel: true];
        let _: () = msg_send![ns_window, setBecomesKeyOnlyIfNeeded: true];
        let _: () = msg_send![
            ns_window,
            setCollectionBehavior: CAN_JOIN_ALL_SPACES | FULL_SCREEN_AUXILIARY
        ];
        // Above normal windows but below the menu bar.
        let _: () = msg_send![ns_window, setLevel: 3i64];
        let _: () = msg_send![ns_window, setHidesOnDeactivate: false];

        // Read back. AppKit drops the bit silently when it disagrees, so the
        // only way to know it took is to ask.
        let applied: usize = msg_send![ns_window, styleMask];
        if applied & NON_ACTIVATING == 0 {
            eprintln!(
                "jarvis-overlay: FOCUS WARNING — nonactivating styleMask was \
                 rejected (mask {applied:#x}); the overlay will steal keyboard \
                 focus from whatever you are typing in"
            );
        } else {
            eprintln!("jarvis-overlay: non-activating panel confirmed");
        }
    }
}

#[cfg(not(target_os = "macos"))]
fn make_non_activating(_window: &tauri::WebviewWindow) {}

/// Wake. The one hotkey, and it has to be registered or the handler is dead
/// code — which is exactly what it was.
const WAKE: &str = "CmdOrCtrl+Shift+J";

/// Dismiss, bound only while the panel is visible. See `present`.
const ESCAPE: &str = "Escape";

fn socket_path() -> String {
    std::env::var("JARVIS_BROKER_SOCKET").unwrap_or_else(|_| {
        let home = std::env::var("HOME").unwrap_or_default();
        format!("{home}/Jarvis/broker.sock")
    })
}

fn main() {
    let path = socket_path();
    let (broker, reader) = match Broker::connect(&path) {
        Ok(pair) => pair,
        Err(err) => {
            // Fail loudly and exit. An overlay that starts without a broker
            // would render an empty window forever and look like a hang; the
            // honest failure is to say the broker is not running.
            eprintln!("jarvis-overlay: cannot reach broker at {path}: {err}");
            std::process::exit(1);
        }
    };

    let _ = broker.call("subscribe", serde_json::json!({}));

    let for_shortcut = Arc::clone(&broker);
    tauri::Builder::default()
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(move |app, shortcut, event| {
                    if event.state() != tauri_plugin_global_shortcut::ShortcutState::Pressed {
                        return;
                    }
                    match shortcut.into_string().as_str() {
                        "Escape" => {
                            if let Some(window) = app.get_webview_window("overlay") {
                                let _ = window.hide();
                            }
                        }
                        _ => {
                            request_wake(&for_shortcut, "hotkey");
                            if let Some(window) = app.get_webview_window("overlay") {
                                let _ = window.show();
                            }
                        }
                    }
                })
                .build(),
        )
        .manage(Arc::clone(&broker))
        .invoke_handler(tauri::generate_handler![approve, dismiss, present])
        .setup(move |app| {
            // Accessory: no Dock icon, no menu bar, never the active app.
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);

            if let Some(window) = app.get_webview_window("overlay") {
                make_non_activating(&window);
            }

            // Register the wake hotkey. Without this the shortcut handler is
            // unreachable: the plugin was built and its handler written, but
            // nothing ever called `register`, so no key combination reached it
            // and the overlay had no ingress of its own at all.
            //
            // A failure here is reported and not fatal. The combination can be
            // taken by another application, and an overlay that refuses to
            // start because a hotkey is busy is worse than one that still
            // shows approvals and says the hotkey is unavailable.
            if let Err(err) = app.global_shortcut().register(WAKE) {
                eprintln!("jarvis-overlay: hotkey {WAKE} unavailable: {err}");
            } else {
                eprintln!("jarvis-overlay: hotkey {WAKE} registered");
            }

            let handle = app.handle().clone();
            std::thread::spawn(move || pump_events(handle, reader));
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("jarvis-overlay failed to start");
}
