"""Operator surface. The kill switch lives here.

    jarvis kill  [reason]     halt the loop, revoke all tool access
    jarvis resume             re-arm (explicit, never automatic)
    jarvis status             tier summary, roots, switch state
    jarvis audit [-n] [--verify]
    jarvis queue [--promote ID | --discard ID]
    jarvis check <tool> <path>   dry-run the policy against a path
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from jarvis import config as config_mod
from jarvis.audit import AuditLog
from jarvis.errors import ConfigError, JarvisError
from jarvis.killswitch import KillSwitch
from jarvis.queue import ActionQueue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis")
    parser.add_argument("--policy", type=Path, default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    kill = sub.add_parser("kill", help="halt the loop and revoke all tool access")
    kill.add_argument("reason", nargs="*", default=[])

    sub.add_parser("resume", help="re-arm tool access")
    sub.add_parser("status", help="show policy and kill-switch state")

    audit = sub.add_parser("audit", help="inspect the audit log")
    audit.add_argument("-n", type=int, default=20)
    audit.add_argument("--verify", action="store_true", help="check the hash chain")

    queue = sub.add_parser("queue", help="list or resolve drafted actions")
    queue.add_argument("--promote", metavar="ID")
    queue.add_argument("--discard", metavar="ID")

    check = sub.add_parser("check", help="dry-run policy against a path")
    check.add_argument("tool")
    check.add_argument("path")
    check.add_argument("--write", action="store_true")

    serve = sub.add_parser("serve", help="run an MCP server on stdio")
    serve.add_argument("server", choices=["fs", "shell"])
    serve.add_argument(
        "--attended",
        action="store_true",
        help=(
            "declare that a human is present for this session. Off by default: "
            "a server that assumed a user was there would be handing itself the "
            "autonomy switch, and confirm-tier work would stop queueing."
        ),
    )

    web = sub.add_parser("web", help="run the local web app (chat + onboarding)")
    web.add_argument("--host", default="127.0.0.1",
                     help="bind address. Defaults to localhost; see web/app.py "
                          "for why that is not a permission control.")
    web.add_argument("--port", type=int, default=8765)

    setupp = sub.add_parser(
        "setup", help="what is ready, what is not, and what to do about it")
    setupp.add_argument("--quick", action="store_true",
                        help="skip the microphone and calendar probes, which "
                             "can wait on a permission dialog")

    briefp = sub.add_parser(
        "brief", help="what today looks like: calendar, reminders, coursework")
    briefp.add_argument("--days", type=int, default=1,
                        help="how far ahead to look (default 1)")
    briefp.add_argument("--canvas", metavar="URL",
                        help="set your Canvas host, e.g. "
                             "https://canvas.school.edu")
    briefp.add_argument("--canvas-token", metavar="TOKEN",
                        help="set your Canvas API token (Canvas -> Account "
                             "-> Settings -> New Access Token)")

    overlay = sub.add_parser(
        "overlay", help="run the broker service and the desktop overlay")
    overlay.add_argument("--no-ui", action="store_true",
                         help="broker service only; attach an overlay later")
    overlay.add_argument("--binary", default=None,
                         help="path to jarvis-overlay (default: the release "
                              "build under overlay/src-tauri/target)")

    pairp = sub.add_parser("pair", help="show the link that pairs your phone")
    pairp.add_argument("--port", type=int, default=8765)

    scanp = sub.add_parser("scan", help="learn about this machine")
    scanp.add_argument("--deep", action="store_true",
                       help="the whole home directory, not a shallow pass")
    scanp.add_argument("--show", action="store_true",
                       help="print the document and exit, scanning nothing")

    voice = sub.add_parser("voice", help="talk to Jarvis out loud")
    voice.add_argument("--wake", action="append", metavar="WORD",
                       help="wake word, repeatable. Default: hey_jarvis")
    voice.add_argument("--stt-model", default="base.en",
                       help="faster-whisper model for the final transcript. "
                            "Partials always use tiny.en for latency.")
    voice.add_argument("--device", type=int, default=None,
                       help="input device index; see --list-devices")
    voice.add_argument("--list-devices", action="store_true",
                       help="list audio devices and exit")
    voice.add_argument("--wake-threshold", type=float, default=None,
                       metavar="N",
                       help="0..1; lower triggers more easily. Defaults to "
                            "settings.wake_threshold, then 0.6. The session "
                            "prints the scores it saw, so set this from "
                            "those rather than by guessing.")

    args = parser.parse_args(argv)

    try:
        cfg = config_mod.load(args.policy)
    except ConfigError as exc:
        # kill must work even when the policy is broken — that is precisely
        # when you are most likely to want it.
        if args.cmd == "kill":
            fallback = KillSwitch(Path.home() / "Jarvis" / "HALTED")
            print(fallback.engage(" ".join(args.reason)).describe())
            return 0
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    switch = KillSwitch(cfg.killswitch_path)

    if args.cmd == "kill":
        state = switch.engage(" ".join(args.reason))
        AuditLog(cfg.audit_path).write("killswitch_engaged", reason=state.reason)
        print(state.describe())
        print("All tool access revoked. `jarvis resume` to re-arm.")
        return 0

    if args.cmd == "resume":
        AuditLog(cfg.audit_path).write("killswitch_released")
        print(switch.release().describe())
        return 0

    if args.cmd == "status":
        print(switch.state().describe())
        print(f"\npolicy:     {args.policy or config_mod.DEFAULT_CONFIG_PATH}")
        print(f"audit:      {cfg.audit_path}")
        print(f"default:    {cfg.default_tier.value}")
        print("\nroots (read+write):")
        for root in cfg.roots:
            print(f"  {root}")
        print("roots (read-only):")
        for root in cfg.read_only_roots or []:
            print(f"  {root}")
        print(f"\ndeny patterns: {len(cfg.deny_patterns)}")
        print("tool rules:")
        for rule in cfg.tool_rules:
            note = f"  # {rule.note}" if rule.note else ""
            print(f"  {rule.name}{note}")
        return 0

    if args.cmd == "audit":
        log = AuditLog(cfg.audit_path)
        if args.verify:
            ok, line, message = log.verify()
            print(("OK: " if ok else f"TAMPERED at line {line}: ") + message)
            return 0 if ok else 1
        for record in log.tail(args.n):
            decision = record.get("decision", record.get("event", ""))
            flag = "!" if record.get("tainted") else " "
            print(
                f"{record.get('iso', '')} {flag} {decision:<18} "
                f"{record.get('tool', '')}  origin={record.get('origin', '-')}"
                + (f"  {record['reason']}" if record.get("reason") else "")
            )
        return 0

    if args.cmd == "queue":
        aq = ActionQueue(cfg.queue_path)
        if args.discard:
            resolved = aq.resolve(args.discard, "discarded")
            print(f"discarded {args.discard}" if resolved else f"no such action {args.discard}")
            return 0 if resolved else 1
        if args.promote:
            action = aq.get(args.promote)
            if action is None:
                print(f"no such action {args.promote}", file=sys.stderr)
                return 1
            print(action.describe())
            print(
                "\nPromotion re-runs full authorization in a foreground turn, "
                "including the taint warning above.\nWire this to your host's "
                "approval UI; the CLI intentionally cannot approve on your behalf."
            )
            return 0
        pending = aq.pending()
        if not pending:
            print("no queued actions")
            return 0
        for action in pending:
            print(action.describe())
            print()
        return 0

    if args.cmd == "setup":
        from jarvis.settings import Settings
        from jarvis.setup import render, run_all

        checks = run_all(Settings.load(), root=cfg.audit_path.parent,
                         quick=args.quick)
        print(render(checks))
        # Exit non-zero when something required is missing, so this can be
        # the last line of an install script.
        return 0 if all(c.status != "missing" for c in checks) else 1

    if args.cmd == "brief":
        from jarvis.brief import gather, render
        from jarvis.settings import Settings

        settings = Settings.load()
        if args.canvas or args.canvas_token:
            if args.canvas:
                settings.canvas_url = args.canvas.rstrip("/")
            if args.canvas_token:
                settings.canvas_token = args.canvas_token
            settings.save()
            print("saved to settings.json (0600, gitignored)\n")

        print(render(gather(settings, days=args.days)))
        return 0

    if args.cmd == "overlay":
        import signal
        import subprocess

        from jarvis.service.server import BrokerService

        # The overlay is a separate process that talks to the broker over a
        # unix socket, and nothing started that socket. Until now the only
        # way to see the overlay was a scratch script — which is how I ran
        # it, and exactly the kind of step that never makes it into anyone
        # else's hands.
        default_binary = (Path(__file__).resolve().parent.parent.parent
                          / "overlay" / "src-tauri" / "target" / "release"
                          / "jarvis-overlay")
        binary = Path(args.binary) if args.binary else default_binary

        service = BrokerService(cfg)
        with service.running() as address:
            print(f"broker listening on {address}")
            if args.no_ui:
                print("no overlay started (--no-ui). Ctrl-C to stop.")
                try:
                    signal.pause()
                except KeyboardInterrupt:
                    print()
                return 0

            if not binary.exists():
                print(f"\nNo overlay binary at {binary}", file=sys.stderr)
                print("Build it first:\n"
                      "  cd overlay/src-tauri && cargo build --release",
                      file=sys.stderr)
                return 4

            print(f"starting {binary.name}  (hotkey: Cmd+Shift+J)")
            # Inherits stdout so the overlay's own logging is visible: a
            # silent child that failed to connect looks identical to one
            # that is working and waiting.
            child = subprocess.Popen([str(binary)], shell=False)
            try:
                child.wait()
            except KeyboardInterrupt:
                print("\nstopping.")
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
        return 0

    if args.cmd == "pair":
        from jarvis.pairing import advice, app_link, best_address, pairing_link
        from jarvis.settings import Settings

        settings = Settings.load()
        token = settings.ensure_access_token()
        settings.save()
        address = best_address()

        print(f"Pair your phone ({address.kind}: {address.detail})\n")
        print(f"  {pairing_link(address, args.port, token)}")
        print(f"  {app_link(address, args.port, token)}\n")
        for line in advice(address):
            print(f"  {line}")
        print(f"\n  Serve it with:  jarvis web --host 0.0.0.0 --port {args.port}")
        return 0

    if args.cmd == "scan":
        from jarvis.audit import AuditLog
        from jarvis.broker import Broker
        from jarvis.profile import scan as run_scan
        from jarvis.servers import introspect

        broker = Broker(cfg, audit=AuditLog(cfg.audit_path))
        path = introspect.document_path(broker)
        if args.show:
            print(path.read_text() if path.exists() else "(no profile yet)")
            return 0
        result = run_scan(deep=args.deep)
        introspect._store(broker, result)
        doc = introspect.document(broker)
        print(f"{len(doc.facts)} fact(s) in {path}")
        if result.withheld:
            print(f"{result.withheld} withheld as too sensitive to send")
        if doc.tombstones:
            print(f"{len(doc.tombstones)} you removed, not relearned")
        print("Edit that file to delete anything. It will stay deleted.")
        return 0

    if args.cmd == "voice":
        from jarvis.settings import Settings
        from jarvis.voice.session import run_voice

        return run_voice(cfg, Settings.load(), wake_words=args.wake,
                         stt_model=args.stt_model, device=args.device,
                         list_devices=args.list_devices,
                         wake_threshold=args.wake_threshold)

    if args.cmd == "web":
        from jarvis.settings import Settings
        from jarvis.web import run as run_web

        settings = Settings.load()
        print(f"Jarvis on http://{args.host}:{args.port}")
        print(f"  policy   {cfg.policy_path}")
        print(f"  roots    {', '.join(str(r) for r in cfg.roots) or '(none declared)'}")
        print(f"  provider {settings.provider}"
              f"{'' if settings.onboarded else '  (setup wizard will run)'}")
        run_web(args.host, args.port, cfg, settings)
        return 0

    if args.cmd == "serve":
        from jarvis.broker import Broker
        from jarvis.provenance import TurnContext
        from jarvis.servers import fs as fs_server
        from jarvis.servers import shell as shell_server
        from jarvis.servers.stdio import serve as run_stdio
        from jarvis.tiers import Origin

        broker = Broker(cfg)
        builder = {"fs": fs_server.build, "shell": shell_server.build}[args.server]
        attended = args.attended
        run_stdio(
            builder(broker),
            turn_factory=lambda: TurnContext(user_present=attended),
            origin=Origin.USER_DIRECTED if attended else Origin.BACKGROUND,
        )
        return 0

    if args.cmd == "check":
        from jarvis.broker import Broker

        broker = Broker(cfg)
        verdict = broker._check_path(args.path, writes=args.write, tool=args.tool)
        tier, rule = cfg.tier_for_tool(args.tool, {"path": args.path})
        if verdict.denied:
            print(f"DENIED  {verdict.reason}\n        rule: {verdict.rule}")
            return 1
        print(f"path OK -> {verdict.path}")
        print(f"tool tier: {tier.value}  (rule: {rule})")
        return 0

    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except JarvisError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
