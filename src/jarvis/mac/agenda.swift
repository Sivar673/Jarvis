// A tiny EventKit reader: today's calendar events and due reminders, as JSON.
//
// AppleScript was the obvious route and it does not work. `every event of c
// whose start date >= ...` enumerates every event in every calendar through
// Apple Events; measured on this machine it had not returned after 20
// seconds and had to be killed. EventKit answers the same question with a
// predicate the store resolves itself.
//
// Built on demand by jarvis/brief.py, not checked in as a binary.

import EventKit
import Foundation

let store = EKEventStore()

func ask(_ kind: EKEntityType) -> Bool {
    let gate = DispatchSemaphore(value: 0)
    var ok = false
    let done: (Bool, Error?) -> Void = { granted, _ in ok = granted; gate.signal() }
    if #available(macOS 14.0, *) {
        if kind == .event { store.requestFullAccessToEvents(completion: done) }
        else { store.requestFullAccessToReminders(completion: done) }
    } else {
        store.requestAccess(to: kind, completion: done)
    }
    // A bounded wait: the TCC prompt blocks until the user answers, and a
    // brief that hangs forever is worse than one that says it could not read
    // the calendar.
    return gate.wait(timeout: .now() + 20) == .success && ok
}

func iso(_ date: Date) -> String {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime]
    return f.string(from: date)
}

func esc(_ s: String) -> String {
    var out = ""
    for c in s.unicodeScalars {
        switch c {
        case "\"": out += "\\\""
        case "\\": out += "\\\\"
        case "\n", "\r", "\t": out += " "
        default:
            if c.value < 0x20 { out += " " } else { out.unicodeScalars.append(c) }
        }
    }
    return out
}

let days = CommandLine.arguments.count > 1 ? (Int(CommandLine.arguments[1]) ?? 1) : 1
let cal = Calendar.current
let start = cal.startOfDay(for: Date())
let end = cal.date(byAdding: .day, value: max(1, days), to: start)!

var events: [String] = []
var reminders: [String] = []
var denied: [String] = []

if ask(.event) {
    let predicate = store.predicateForEvents(withStart: start, end: end, calendars: nil)
    for e in store.events(matching: predicate).sorted(by: { $0.startDate < $1.startDate }) {
        let title = esc(e.title ?? "(untitled)")
        let where_ = esc(e.location ?? "")
        events.append("""
        {"title":"\(title)","start":"\(iso(e.startDate))","end":"\(iso(e.endDate))",\
        "allday":\(e.isAllDay),"calendar":"\(esc(e.calendar?.title ?? ""))","where":"\(where_)"}
        """)
    }
} else {
    denied.append("\"calendar\"")
}

if ask(.reminder) {
    let gate = DispatchSemaphore(value: 0)
    let predicate = store.predicateForIncompleteReminders(
        withDueDateStarting: nil, ending: end, calendars: nil)
    store.fetchReminders(matching: predicate) { found in
        for r in (found ?? []) {
            guard let due = r.dueDateComponents?.date else { continue }
            reminders.append("""
            {"title":"\(esc(r.title ?? "(untitled)"))","due":"\(iso(due))",\
            "overdue":\(due < start),"list":"\(esc(r.calendar?.title ?? ""))"}
            """)
        }
        gate.signal()
    }
    _ = gate.wait(timeout: .now() + 15)
} else {
    denied.append("\"reminders\"")
}

print("""
{"events":[\(events.joined(separator: ","))],\
"reminders":[\(reminders.joined(separator: ","))],\
"denied":[\(denied.joined(separator: ","))]}
""")
