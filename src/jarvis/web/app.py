"""FastAPI app: one page, a handful of endpoints, no policy of its own.

This is a *client* of the permission layer in exactly the way the overlay and
the voice pipeline are. It creates turns, hands text to the agent, renders
what comes back, and relays approvals. It never decides whether something is
allowed — when it wants to know, it asks the broker and reports the answer.

## Binding to localhost, and why that is not the security boundary

The server binds 127.0.0.1 by default. That keeps it off the LAN, but it is
not a permission control: anything running as this user can reach it, which is
the same honest limit the unix socket has had since Phase 3. The controls that
matter are the broker's, and they apply identically to a request arriving here
and to one arriving from the voice pipeline.

Phase 2 exposes this to a phone, at which point the bind address stops being
even a speed bump and the Phase 5 device identity becomes load-bearing. Until
then: localhost, and no authentication, stated rather than implied.
"""

from __future__ import annotations

from dataclasses import replace

import json
import sys
import queue
import secrets
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from jarvis.agent import Agent
from jarvis.audit import AuditLog
from jarvis.broker import Broker
from jarvis.config import PolicyConfig
from jarvis.device import host
from jarvis.killswitch import KillSwitch
from jarvis.llm import ProviderConfig, build_provider, known_providers
from jarvis.llm.router import Router, Task
from jarvis.provenance import TurnContext
from jarvis.rag import KnowledgeIndex, load_document, load_folder
from jarvis.servers import fs as fs_server
from jarvis.servers import browse as browse_server
from jarvis.servers import control as control_server
from jarvis.servers import fsx as fsx_server
from jarvis.servers import agenda as agenda_server
from jarvis.servers import introspect as introspect_server
from jarvis.servers import osctl as osctl_server
from jarvis.servers import perceive as perceive_server
from jarvis.servers.mcpbridge import MCPBridge
from jarvis.servers import shell as shell_server
from jarvis.profile import scan
from jarvis.settings import Settings

STATIC = Path(__file__).resolve().parent / "static"


class ChatRequest(BaseModel):
    message: str


class SettingsRequest(BaseModel):
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    temperature: float | None = None
    rag_enabled: bool | None = None
    use_embeddings: bool | None = None
    onboarded: bool | None = None


class KnowledgeRequest(BaseModel):
    path: str
    recursive: bool = True


class AutonomyRequest(BaseModel):
    enabled: bool
    ttl_minutes: int | None = None
    path_prefix: str | None = None


class ModeRequest(BaseModel):
    mode: str
    ttl_minutes: int | None = None
    path_prefix: str | None = None


class ApprovalRequest(BaseModel):
    approve: bool


class JarvisApp:
    """Holds the one broker, the one index, and the live agent.

    Rebuilt rather than mutated when the provider changes, because a provider
    swap mid-conversation with a half-applied config is the kind of state that
    produces bug reports nobody can reproduce.
    """

    def __init__(self, config: PolicyConfig, settings: Settings):
        self.config = config
        self.settings = settings
        self.audit = AuditLog(config.audit_path)
        self.killswitch = KillSwitch(config.killswitch_path)
        self.broker = Broker(config, audit=self.audit, killswitch=self.killswitch)
        self.servers = [fs_server.build(self.broker),
                        fsx_server.build(self.broker),
                        osctl_server.build(self.broker),
                        introspect_server.build(self.broker),
                        agenda_server.build(self.broker, settings),
                        perceive_server.build(self.broker),
                        control_server.build(self.broker),
                        browse_server.build(self.broker),
                        shell_server.build(self.broker)]
        self.mcp = MCPBridge(self.broker,
                             config.audit_path.parent / "mcp_servers.json")
        try:
            report = self.mcp.start()
            if report["servers"]:
                self.servers.append(self.mcp.server)
                self.audit.write("mcp_started", servers=report["servers"],
                                 tools=report["tools"],
                                 failures=report["failures"] or None)
        except Exception as exc:  # noqa: BLE001 - a bad config must not stop Jarvis
            self.mcp.failures["config"] = f"{type(exc).__name__}: {exc}"

        self.index = KnowledgeIndex(self._index_path(), embed=self._embed_fn())
        self.device = host()
        self.turn: TurnContext | None = None
        self.agent = self._build_agent()
        self._lock = threading.Lock()

    def _index_path(self) -> Path:
        return self.config.audit_path.parent / "knowledge.jsonl"

    def _embed_fn(self):
        if not self.settings.rag.use_embeddings:
            return None
        provider = build_provider(self.settings.provider_config())
        embed = getattr(provider, "embed", None)
        # Only Ollama exposes embeddings here. Asking a provider that cannot
        # embed to embed would fail on the first document, long after the user
        # clicked the toggle, so it degrades to TF-IDF now and says so.
        return embed if callable(embed) else None

    def _build_agent(self) -> Agent:
        provider = build_provider(self.settings.provider_config())
        return Agent(self.settings, self.broker, provider, self.servers,
                     index=self.index, router=self._build_router())

    def _build_router(self) -> Router:
        """A router that knows which providers actually have a key.

        Availability is asked of each provider rather than assumed from the
        settings file, because a provider that is not the configured one can
        still have its key in the environment — which is the only place a
        second provider's key can live, settings having room for one.
        """
        available = set()
        for name in known_providers():
            try:
                base = self.settings.provider_config()
                config = replace(
                    base, name=name,
                    api_key=(base.api_key if name == self.settings.provider
                             else ""))
                ok, _why = build_provider(config).available()
                if ok:
                    available.add(name)
            except Exception:                                # noqa: BLE001
                continue
        try:
            preferences = self.settings.routing.as_preferences()
        except ValueError as exc:
            # A misconfigured route must not take Jarvis down, but it must
            # not be swallowed either: the user believes they configured
            # something, and silence would let them keep believing it.
            print(f"ignoring routing config: {exc}", file=sys.stderr)
            preferences = {}
        return Router(available=frozenset(available),
                      fallback_provider=self.settings.provider,
                      fallback_model=self.settings.model,
                      local_embed_model=self.settings.rag.embed_model,
                      preferences=preferences)

    def rebuild(self) -> None:
        self.index = KnowledgeIndex(self._index_path(), embed=self._embed_fn())
        self.agent = self._build_agent()

    def new_turn(self) -> TurnContext:
        """One turn per exchange. Taint accumulates inside it and dies with it."""
        self.turn = TurnContext(user_present=True, device=self.device,
                                recorder=self.broker.chain.recorder)
        return self.turn


def build_app(config: PolicyConfig | None = None,
              settings: Settings | None = None) -> FastAPI:
    from jarvis.config import load as load_policy

    config = config or load_policy()
    settings = settings or Settings.load()
    state = JarvisApp(config, settings)

    app = FastAPI(title="Jarvis", docs_url=None, redoc_url=None)
    app.state.jarvis = state

    LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}

    @app.middleware("http")
    async def require_token_off_device(request: Request, call_next):
        """A client that is not on this machine must present the token.

        Keyed on the *client* address rather than on the bind address, so the
        rule is the same however the server was started: local stays
        frictionless, anything arriving over the network does not.

        Only `/api/*` is gated. The page, its script and its icons are not
        secret and have to load before a phone can present anything — the
        pairing link carries the token in the query string precisely so the
        first load can hand it to the client, which then keeps it.

        This is a shared bearer secret, which is **weaker than the device
        identity built in Phase 5**: it proves whoever holds the link, not
        which device, and it cannot be revoked per device. It is here because
        the alternative for V1 was binding the LAN with no authentication at
        all. Replacing it with the Ed25519 enrollment in identity.py is the
        first thing Phase 2 proper should do.
        """
        if request.url.path.startswith("/api/"):
            client = request.client.host if request.client else ""
            if client not in LOOPBACK:
                expected = state.settings.access_token
                offered = (request.headers.get("authorization", "")
                           .removeprefix("Bearer ").strip()
                           or request.query_params.get("token", ""))
                if not expected or not secrets.compare_digest(offered, expected):
                    state.audit.write("web_auth_refused", client=client,
                                      path=request.url.path)
                    return JSONResponse(
                        {"detail": "this device is not paired; open the pairing "
                                   "link shown by `jarvis web --host 0.0.0.0`"},
                        status_code=401)
        return await call_next(request)

    # -- status and settings ---------------------------------------------

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        provider = build_provider(state.settings.provider_config())
        ready, detail = provider.available()
        return {
            "settings": state.settings.redacted(),
            "provider": {"name": state.settings.provider, "ready": ready,
                         "detail": detail,
                         "needs_key": provider.needs_key,
                         "help_url": provider.help_url,
                         "setup_hint": provider.setup_hint},
            "providers": known_providers(),
            "knowledge": state.index.stats(),
            "roots": [str(r) for r in state.config.roots],
            "tools": sorted({n for s in state.servers for n in s._tools}),
            "autonomy": {"mode": state.settings.autonomy.mode,
                         "enabled": state.settings.autonomy.enabled,
                         "live_grants": len(state.broker.standing.active()),
                         "attended": state.broker.standing.attended},
            "mcp": state.mcp.status(),
            "killswitch": state.killswitch.state().describe(),
            "pending_approval": bool(state.agent.pending),
        }

    @app.get("/api/providers")
    def providers() -> list[dict[str, Any]]:
        out = []
        for name in known_providers():
            provider = build_provider(ProviderConfig(name=name))
            ready, detail = provider.available()
            entry = {"name": name, "ready": ready, "detail": detail,
                     "needs_key": provider.needs_key,
                     "help_url": provider.help_url,
                     "setup_hint": provider.setup_hint, "models": []}
            if name == "ollama":
                entry["models"] = provider.models()
            out.append(entry)
        return out

    @app.post("/api/settings")
    def update_settings(request: SettingsRequest) -> dict[str, Any]:
        changed = request.model_dump(exclude_none=True)
        for field in ("provider", "model", "api_key", "base_url", "temperature",
                      "onboarded"):
            if field in changed:
                setattr(state.settings, field, changed[field])
        if "rag_enabled" in changed:
            state.settings.rag.enabled = changed["rag_enabled"]
        if "use_embeddings" in changed:
            state.settings.rag.use_embeddings = changed["use_embeddings"]
        state.settings.save()
        state.rebuild()
        return {"ok": True, "settings": state.settings.redacted()}

    # -- knowledge --------------------------------------------------------

    @app.get("/api/knowledge")
    def knowledge() -> dict[str, Any]:
        return {"stats": state.index.stats(), "sources": state.index.sources()}

    @app.post("/api/knowledge/add")
    def add_knowledge(request: KnowledgeRequest) -> dict[str, Any]:
        target = Path(request.path).expanduser()
        if not target.exists():
            raise HTTPException(404, f"no such path: {target}")
        documents = (load_folder(target, recursive=request.recursive)
                     if target.is_dir() else [load_document(target)])
        summary = state.index.add_documents(documents)
        skipped = [{"file": str(d.path), "why": d.skipped}
                   for d in documents if d.skipped][:25]
        if str(target) not in state.settings.rag.indexed_paths:
            state.settings.rag.indexed_paths.append(str(target))
            state.settings.save()
        state.audit.write("knowledge_indexed", path=str(target),
                          chunks=summary["chunks"], files=len(documents))
        return {**summary, "skipped": skipped, "stats": state.index.stats()}

    @app.post("/api/knowledge/forget")
    def forget_knowledge(request: KnowledgeRequest) -> dict[str, Any]:
        removed = state.index.forget_source(request.path)
        return {"removed": removed, "stats": state.index.stats()}

    # -- chat --------------------------------------------------------------

    @app.post("/api/chat")
    def chat(request: ChatRequest) -> StreamingResponse:
        """Server-sent events: text chunks, then one `done` frame.

        The agent is synchronous and the model can take a minute, so it runs
        on a worker thread and pushes chunks through a queue. Returning the
        whole reply at once would be simpler and would mean staring at a
        spinner for the length of a local model's generation.
        """
        halted = state.killswitch.state()
        if halted.engaged:
            # The broker already refuses every tool while the switch is
            # engaged, so nothing could change the machine either way. This
            # refuses the *conversation* too, because a user who pressed
            # "Stop everything" and then watched Jarvis keep answering would
            # reasonably conclude the button did nothing. The authoritative
            # guarantee is still the broker's; this is the honest UI of it.
            def halted_stream():
                payload = {"error": f"halted — {halted.describe()}", "halted": True}
                yield f"event: done\ndata: {json.dumps(payload)}\n\n"

            return StreamingResponse(halted_stream(),
                                     media_type="text/event-stream")

        def stream():
            chunks: queue.Queue = queue.Queue()
            result: dict[str, Any] = {}

            def work():
                try:
                    with state._lock:
                        turn = state.new_turn()
                        answer = state.agent.respond(
                            request.message, turn,
                            on_chunk=lambda piece: chunks.put(("chunk", piece)),
                            on_step=lambda step: chunks.put(("step", step.to_wire())),
                            task=Task.CHAT)
                    result["turn"] = answer
                except Exception as exc:  # noqa: BLE001 - surface, never hang
                    result["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    chunks.put(("end", None))

            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            while True:
                kind, payload = chunks.get()
                if kind == "end":
                    break
                if kind == "step":
                    # What the model is *doing*, as it does it. A tool round
                    # emits no tokens, so without these the UI has nothing to
                    # show for the length of a model call.
                    yield f"event: step\ndata: {json.dumps(payload)}\n\n"
                else:
                    yield f"event: chunk\ndata: {json.dumps({'text': payload})}\n\n"
            worker.join(timeout=5)

            answer = result.get("turn")
            if answer is None:
                done = {"error": result.get("error", "no response")}
            else:
                done = {
                    "reply": answer.reply, "citations": answer.citations,
                    "tainted": answer.tainted, "rounds": answer.rounds,
                    "halted": answer.halted, "error": answer.error,
                    "elapsed_ms": round(answer.elapsed_ms),
                    "tools": [{"name": t.name, "ok": t.ok, "text": t.text[:2000],
                               "needs_approval": t.needs_approval}
                              for t in answer.tools],
                    "stopped_looping": answer.stopped_looping,
                    "pending_approval": (
                        {"prompt": answer.pending_approval.prompt_render,
                         "tool": answer.pending_approval.name}
                        if answer.pending_approval else None),
                }
            yield f"event: done\ndata: {json.dumps(done)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    @app.post("/api/approval")
    def approval(request: ApprovalRequest) -> dict[str, Any]:
        if state.agent.pending is None:
            raise HTTPException(409, "nothing is awaiting approval")
        if not request.approve:
            state.agent.reject_pending()
            return {"ok": True, "approved": False}
        turn = state.turn
        if turn is None:
            raise HTTPException(409, "the turn this approval belongs to is gone")
        outcome = state.agent.approve_pending(turn, channel="web",
                                              device=state.device)
        return {"ok": True, "approved": True,
                "tool": {"name": outcome.name, "ok": outcome.ok,
                         "text": outcome.text[:2000]}}

    # -- autonomy and the kill switch --------------------------------------

    @app.post("/api/profile/scan")
    def profile_scan() -> dict[str, Any]:
        """Run the first-run scan. Called by the setup wizard, and by hand.

        `profile.scan` is confirm-tier and on `NEVER_AUTOMATIC`, and that is
        about the *model*: nothing it infers should be able to start a walk of
        the whole home directory. This path is the user pressing Finish in
        their own setup wizard, which is the approval — the same reason
        `/api/autonomy` can turn on autonomous mode without prompting for a
        second confirmation of the click that asked for it.

        It is still recorded. The scan is anchored in the audit chain like any
        other consequential act, so "when did Jarvis read my disk" has an
        answer that does not depend on remembering.
        """
        turn = state.turn or state.new_turn()
        result = scan()
        path = introspect_server._store(state.broker, result)
        state.broker.chain.anchor(
            "profile_scan", turn,
            facts=len(result.facts), withheld=result.withheld,
            seconds=result.seconds, exhausted=result.exhausted,
            path=str(path),
        )
        return {"facts": len(result.facts), "withheld": result.withheld,
                "seconds": result.seconds, "exhausted": result.exhausted,
                "skipped": result.skipped}

    @app.post("/api/autonomy")
    def autonomy(request: AutonomyRequest) -> dict[str, Any]:
        settings = state.settings.autonomy
        if request.ttl_minutes is not None:
            settings.ttl_minutes = max(1, min(request.ttl_minutes, 720))
        if request.path_prefix is not None:
            settings.path_prefix = request.path_prefix
        settings.enabled = request.enabled
        settings.auto_tier_ceiling = "confirm" if request.enabled else "auto"
        state.settings.save()
        if not request.enabled:
            return {"enabled": False, "revoked": state.agent.disable_autonomy()}
        return state.agent.enable_autonomy(state.turn or state.new_turn())

    @app.post("/api/mode")
    def set_mode(request: ModeRequest) -> dict[str, Any]:
        """Switch autonomy mode. The only way the UI changes what runs
        unprompted — and it changes it by replacing standing grants, not by
        setting a flag anything consults at decision time."""
        from jarvis.autonomy import Mode, Scope

        try:
            mode = Mode(request.mode.lower())
        except ValueError:
            raise HTTPException(
                400, f"unknown mode {request.mode!r}; expected one of "
                     f"{', '.join(m.value for m in Mode)}") from None

        scope = Scope(
            path_prefix=Path(request.path_prefix).expanduser()
            if request.path_prefix else None,
            ttl_minutes=request.ttl_minutes or 60,
        )
        turn = state.turn or state.new_turn()
        report = state.agent.set_mode(mode, turn, scope)

        state.settings.autonomy.enabled = mode is not Mode.SUPERVISED
        state.settings.autonomy.auto_tier_ceiling = (
            "auto" if mode is Mode.SUPERVISED else "confirm")
        state.settings.autonomy.ttl_minutes = scope.clamp().ttl_minutes
        state.settings.autonomy.mode = mode.value
        state.settings.save()
        return report

    @app.post("/api/killswitch")
    def engage_killswitch() -> dict[str, Any]:
        state.killswitch.engage("engaged from the web UI")
        return {"killswitch": state.killswitch.state().describe()}

    @app.post("/api/killswitch/release")
    def release_killswitch() -> dict[str, Any]:
        state.killswitch.release()
        return {"killswitch": state.killswitch.state().describe()}

    @app.get("/api/mcp")
    def mcp_status() -> dict[str, Any]:
        """What external servers are connected, and what still needs a tier.

        `needs_rules` is the number of discovered tools policy has no rule
        for. Those cannot run — default_tier is never — so this is a to-do
        list rather than a warning."""
        return {**state.mcp.status(), "rules": state.mcp.missing_rules()}

    @app.get("/api/audit")
    def audit_tail(count: int = 40) -> dict[str, Any]:
        ok, bad_line, message = state.audit.verify()
        return {"verified": ok, "bad_line": bad_line, "message": message,
                "records": state.audit.tail(min(count, 200))}

    # -- static -------------------------------------------------------------

    if STATIC.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")

        @app.get("/")
        def index_page() -> FileResponse:
            return FileResponse(STATIC / "index.html")

        @app.get("/sw.js")
        def service_worker() -> FileResponse:
            """Served from the root, which is the only way it can claim it.

            A service worker's scope defaults to its own directory and cannot
            be widened above it without a `Service-Worker-Allowed` header, so
            `/static/sw.js` registering for scope `/` fails outright. The
            browser's message for this is "An unknown error occurred when
            fetching the script", which says nothing about scope — found by
            loading the page and reading the console, not by review.
            """
            return FileResponse(STATIC / "sw.js",
                                media_type="application/javascript")

    return app


def lan_address() -> str:
    """This machine's address on the LAN, for the pairing link.

    Uses a UDP socket to a public address to learn which interface the
    kernel would route through. Nothing is sent — UDP connect only sets the
    socket's peer — and it beats `gethostbyname(gethostname())`, which
    returns 127.0.0.1 on a lot of Linux installs.
    """
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))      # TEST-NET-1, never routed
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def run(host_address: str = "127.0.0.1", port: int = 8765,
        config: PolicyConfig | None = None,
        settings: Settings | None = None) -> None:
    import uvicorn

    settings = settings or Settings.load()
    if host_address not in ("127.0.0.1", "localhost", "::1"):
        token = settings.ensure_access_token()
        address = lan_address() if host_address == "0.0.0.0" else host_address
        print()
        print("  Reachable from your network. Open this on your phone, then")
        print("  use Share -> Add to Home Screen:")
        print()
        print(f"      http://{address}:{port}/?token={token}")
        print()
        print("  Anyone who has that link has the same access you do. The")
        print("  token is a shared secret, not a device identity — see")
        print("  web/app.py. Over the open internet, put it behind Tailscale")
        print("  or a Cloudflare Tunnel rather than forwarding a port.")
        print()

    uvicorn.run(build_app(config, settings), host=host_address, port=port,
                log_level="warning")
