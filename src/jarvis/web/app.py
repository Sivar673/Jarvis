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

import json
import queue
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from jarvis.agent import Agent
from jarvis.audit import AuditLog
from jarvis.broker import Broker
from jarvis.config import PolicyConfig
from jarvis.device import host
from jarvis.killswitch import KillSwitch
from jarvis.llm import ProviderConfig, build_provider, known_providers
from jarvis.provenance import TurnContext
from jarvis.rag import KnowledgeIndex, load_document, load_folder
from jarvis.servers import fs as fs_server
from jarvis.servers import shell as shell_server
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
        self.servers = [fs_server.build(self.broker), shell_server.build(self.broker)]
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
                     index=self.index)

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
            "autonomy": {"enabled": state.settings.autonomy.enabled,
                         "live_grants": len(state.broker.standing.active()),
                         "attended": state.broker.standing.attended},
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
                            on_chunk=lambda piece: chunks.put(("chunk", piece)))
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

    @app.post("/api/killswitch")
    def engage_killswitch() -> dict[str, Any]:
        state.killswitch.engage("engaged from the web UI")
        return {"killswitch": state.killswitch.state().describe()}

    @app.post("/api/killswitch/release")
    def release_killswitch() -> dict[str, Any]:
        state.killswitch.release()
        return {"killswitch": state.killswitch.state().describe()}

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

    return app


def run(host_address: str = "127.0.0.1", port: int = 8765,
        config: PolicyConfig | None = None,
        settings: Settings | None = None) -> None:
    import uvicorn

    uvicorn.run(build_app(config, settings), host=host_address, port=port,
                log_level="warning")
