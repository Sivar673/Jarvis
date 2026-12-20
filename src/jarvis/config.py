"""Policy configuration.

Loaded from policy.toml. The loader is strict on purpose: an unknown key or
an unparseable tier is a hard error rather than a silently ignored line,
because a typo'd deny rule that quietly does nothing is the worst possible
failure mode for this file.

Defaults are fail-closed. A request that matches no rule is denied, and the
root list starts empty — the layer grants nothing until roots are declared.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from jarvis.errors import ConfigError
from jarvis.tiers import Tier

DEFAULT_CONFIG_PATH = Path(
    os.environ.get("JARVIS_POLICY", Path.home() / "Jarvis" / "policy.toml")
)

# Patterns that are never readable regardless of where they sit, including
# inside a declared root. Matched case-folded against every component of the
# resolved path, so `~/proj/.env` and `~/proj/config/.ENV` both hit.
CREDENTIAL_PATTERNS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker/config.json",
    ".env",
    ".envrc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials.json",
    "secrets.yaml",
    "secrets.yml",
    ".pem",
    ".p12",
    ".pfx",
    ".keystore",
    "keychain",
    "login.keychain-db",
    "shadow",
    ".bash_history",
    ".zsh_history",
)


@dataclass(frozen=True)
class ToolRule:
    """Tier assignment for a named tool, optionally narrowed by argument."""

    tool: str
    tier: Tier
    when: dict[str, str] = field(default_factory=dict)
    note: str = ""
    escalate: str = ""
    """Name of a predicate in `webrisk.PREDICATES`, or empty.

    When it fires, this rule's tier is raised to CONFIRM for that call.
    It can only raise: a predicate cannot turn a confirm into an auto, so
    the invariant in tiers.py — that adding a rule tightens and never
    loosens — survives the addition of this field.

    It exists because the browser's tools are each two different acts.
    `browser.click` is "click the third result" and "click Place order";
    at confirm Jarvis cannot search the web without a tap per click, and
    at auto it clicks anything. The tier answers for the common case and
    the predicate takes back the subset that commits something.
    """

    def effective(self, args: dict) -> tuple[Tier, str]:
        """This rule's tier for these arguments, and why."""
        if not self.escalate:
            return self.tier, self.name
        from jarvis import webrisk
        predicate = webrisk.PREDICATES[self.escalate]
        reason = predicate(args)
        if not reason:
            return self.tier, self.name
        return Tier.strictest(self.tier, Tier.CONFIRM), f"{self.tool}: {reason}"

    def matches(self, tool: str, args: dict) -> bool:
        if self.tool != tool and self.tool != "*":
            return False
        for key, expected in self.when.items():
            actual = args.get(key)
            if actual is None or expected not in str(actual):
                return False
        return True

    @property
    def name(self) -> str:
        suffix = f"[{','.join(f'{k}~{v}' for k, v in self.when.items())}]" if self.when else ""
        return f"{self.tool}{suffix}={self.tier.value}"


@dataclass(frozen=True)
class TierPolicy:
    """What earns a write into one memory tier.

    This is the design problem of the memory tier, and it lives here — in the
    file the operator edits — rather than in a prompt buried in the code. The
    assistant does not decide what is worth remembering; policy decides what is
    *eligible* to be remembered, and the assistant proposes within that.

    Admission is not approval and does not replace it. Whether the user is
    asked at all is the tool tier's job (`[[tools]] tool = "memory.write"`),
    which is the machinery every other action already goes through. These
    rules run afterwards and answer a different question: **a user saying yes
    is not enough to make something a long-term belief.** Hostile content the
    user waved through in a hurry is exactly what a durable store must not
    silently accumulate.
    """

    max_entries: int
    max_bytes: int
    allow_tainted: bool
    """Whether content derived from untrusted input may enter this tier.

    True for working context — a page you just read informing the next turn is
    the entire point of it, and the taint travels with the record. False for
    durable, because "the assistant permanently believes something a web page
    said" is a different and much worse proposition than "the assistant is
    still thinking about a page it read four turns ago"."""

    allow_inferred: bool
    """Whether the assistant may write without being asked to."""

    require_user_present: bool
    ttl_days: int = 0
    """0 means no expiry. Applied on read, not by a sweeper: a record that has
    aged out stops being recalled immediately, whether or not anything has run
    since."""

    deny_content: tuple[str, ...] = ()
    """Substrings that disqualify content from this tier, case-folded.

    **This is a lint, not a boundary**, and the distinction matters enough to
    say twice. Classification by content is not a security control — that is
    the argument provenance.py makes for tracking taint by channel — and
    anything here can be evaded by rewording. It exists because "remember my
    password is hunter2" is a thing users say to assistants, and refusing the
    obvious cases is worth doing even though refusing all cases is impossible.
    Nothing else in the system depends on it catching anything."""


DEFAULT_WORKING = TierPolicy(
    max_entries=64, max_bytes=16_384, allow_tainted=True, allow_inferred=True,
    require_user_present=False,
)
DEFAULT_DURABLE = TierPolicy(
    max_entries=500, max_bytes=4_096, allow_tainted=False, allow_inferred=False,
    require_user_present=True, ttl_days=0,
    deny_content=("password", "passwd", "api key", "api_key", "secret key",
                  "private key", "-----begin", "seed phrase", "cvv"),
)


@dataclass(frozen=True)
class MemoryPolicy:
    working: TierPolicy = DEFAULT_WORKING
    durable: TierPolicy = DEFAULT_DURABLE

    def tier(self, name: str) -> TierPolicy:
        if name == "working":
            return self.working
        if name == "durable":
            return self.durable
        raise ConfigError(f"unknown memory tier {name!r}")


@dataclass(frozen=True)
class PolicyConfig:
    roots: list[Path]
    """Resolved project roots. Filesystem access outside these is denied."""

    read_only_roots: list[Path] = field(default_factory=list)
    """Readable but never writable, even at confirm tier."""

    deny_patterns: tuple[str, ...] = CREDENTIAL_PATTERNS
    tool_rules: list[ToolRule] = field(default_factory=list)
    default_tier: Tier = Tier.NEVER
    """Unmatched tools are denied. Adding a tool requires adding a rule."""

    audit_path: Path = field(default_factory=lambda: Path.home() / "Jarvis" / "audit.jsonl")
    killswitch_path: Path = field(default_factory=lambda: Path.home() / "Jarvis" / "HALTED")
    queue_path: Path = field(default_factory=lambda: Path.home() / "Jarvis" / "queue.jsonl")
    memory_path: Path = field(default_factory=lambda: Path.home() / "Jarvis" / "memory.jsonl")
    """The durable store. Protected *and* secret — see selfprotect.py."""

    memory: MemoryPolicy = field(default_factory=MemoryPolicy)

    policy_path: Path = field(default_factory=lambda: DEFAULT_CONFIG_PATH)
    """Where this config was loaded from.

    Carried on the config so `selfprotect` can refuse tool writes to it. A
    policy that does not know its own location cannot protect itself, and
    hardcoding the default here would miss `--policy /elsewhere.toml`.
    """

    def tier_for_tool(self, tool: str, args: dict) -> tuple[Tier, str]:
        """Strictest matching rule wins; unmatched falls to default_tier."""
        best: Tier | None = None
        best_rule = "default"
        for rule in self.tool_rules:
            if rule.matches(tool, args):
                tier, why = rule.effective(args)
                if best is None or tier > best:
                    best, best_rule = tier, why
        if best is None:
            return self.default_tier, f"default={self.default_tier.value}"
        return best, best_rule


def _parse_escalate(value, path, tool: str) -> str:
    """Resolve an `escalate = "..."` name, loudly.

    An unknown name is a config error rather than a no-op. A predicate
    that silently does not exist would read, in the file the operator
    edits, exactly like a gate that is in place — which is the worst way
    for a permission layer to be wrong.
    """
    if value is None:
        return ""
    from jarvis import webrisk
    name = str(value)
    if name not in webrisk.PREDICATES:
        known = ", ".join(sorted(webrisk.PREDICATES))
        raise ConfigError(
            f"{path}: tool {tool} has escalate = {name!r}, which is not a "
            f"known predicate. Known: {known}")
    return name


def _parse_tier(value: str, context: str) -> Tier:
    try:
        return Tier(value)
    except ValueError:
        raise ConfigError(
            f"{context}: unknown tier {value!r}; expected one of "
            f"{', '.join(t.value for t in Tier)}"
        ) from None


def load(path: Path | None = None) -> PolicyConfig:
    path = path or DEFAULT_CONFIG_PATH
    if not path.exists():
        raise ConfigError(
            f"no policy at {path}. The permission layer refuses to run without "
            f"an explicit policy; copy policy.example.toml and declare your roots."
        )

    with path.open("rb") as handle:
        raw = tomllib.load(handle)

    unknown = set(raw) - {"roots", "audit", "killswitch", "queue", "tools", "deny",
                          "memory"}
    if unknown:
        raise ConfigError(f"{path}: unknown top-level section(s): {sorted(unknown)}")

    roots_section = raw.get("roots", {})
    roots = [Path(p).expanduser().resolve() for p in roots_section.get("allow", [])]
    read_only = [Path(p).expanduser().resolve() for p in roots_section.get("read_only", [])]
    if not roots and not read_only:
        raise ConfigError(f"{path}: no roots declared; the layer would grant nothing")

    missing = [r for r in roots if not r.exists()]
    if missing:
        raise ConfigError(
            f"{path}: declared root(s) do not exist: {[str(m) for m in missing]}. "
            f"A non-existent root is almost always a typo, and a typo'd root "
            f"silently narrows policy."
        )

    rules: list[ToolRule] = []
    for entry in raw.get("tools", []):
        if "tool" not in entry or "tier" not in entry:
            raise ConfigError(f"{path}: [[tools]] entry needs both 'tool' and 'tier': {entry}")
        rules.append(
            ToolRule(
                tool=entry["tool"],
                tier=_parse_tier(entry["tier"], f"{path}: tool {entry['tool']}"),
                when={k: str(v) for k, v in entry.get("when", {}).items()},
                note=entry.get("note", ""),
                escalate=_parse_escalate(entry.get("escalate"), path, entry["tool"]),
            )
        )

    deny_section = raw.get("deny", {})
    extra_deny = tuple(str(p).casefold() for p in deny_section.get("patterns", []))

    home = Path.home()
    memory_section = raw.get("memory", {})
    unknown_memory = set(memory_section) - {"path", "working", "durable"}
    if unknown_memory:
        raise ConfigError(
            f"{path}: unknown key(s) in [memory]: {sorted(unknown_memory)}"
        )
    memory = MemoryPolicy(
        working=_parse_tier_policy(memory_section.get("working"), DEFAULT_WORKING,
                                   f"{path}: [memory.working]"),
        durable=_parse_tier_policy(memory_section.get("durable"), DEFAULT_DURABLE,
                                   f"{path}: [memory.durable]"),
    )
    return PolicyConfig(
        roots=roots,
        read_only_roots=read_only,
        deny_patterns=CREDENTIAL_PATTERNS + extra_deny,
        tool_rules=rules,
        audit_path=Path(raw.get("audit", {}).get("path", home / "Jarvis" / "audit.jsonl")).expanduser(),
        killswitch_path=Path(raw.get("killswitch", {}).get("path", home / "Jarvis" / "HALTED")).expanduser(),
        queue_path=Path(raw.get("queue", {}).get("path", home / "Jarvis" / "queue.jsonl")).expanduser(),
        memory_path=Path(memory_section.get("path", home / "Jarvis" / "memory.jsonl")).expanduser(),
        memory=memory,
        policy_path=path.expanduser().resolve(),
    )


def _parse_tier_policy(raw: dict | None, default: TierPolicy, context: str) -> TierPolicy:
    """Strict, like the rest of this loader.

    A typo'd key in a memory policy is the same failure mode as a typo'd deny
    rule: a line that looks like it tightens something and does nothing. The
    difference here is that the mistake is silently *permissive* — writing
    `allow_taint = false` instead of `allow_tainted` leaves the default in
    place, and for a tier whose default is True that opens the store to
    untrusted content.
    """
    if raw is None:
        return default
    known = {"max_entries", "max_bytes", "allow_tainted", "allow_inferred",
             "require_user_present", "ttl_days", "deny_content"}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(
            f"{context}: unknown key(s) {sorted(unknown)}; expected {sorted(known)}"
        )
    for flag in ("allow_tainted", "allow_inferred", "require_user_present"):
        if flag in raw and not isinstance(raw[flag], bool):
            raise ConfigError(f"{context}: {flag} must be true or false")
    for number in ("max_entries", "max_bytes", "ttl_days"):
        if number in raw and (not isinstance(raw[number], int) or raw[number] < 0):
            raise ConfigError(f"{context}: {number} must be a non-negative integer")
    return TierPolicy(
        max_entries=raw.get("max_entries", default.max_entries),
        max_bytes=raw.get("max_bytes", default.max_bytes),
        allow_tainted=raw.get("allow_tainted", default.allow_tainted),
        allow_inferred=raw.get("allow_inferred", default.allow_inferred),
        require_user_present=raw.get("require_user_present",
                                     default.require_user_present),
        ttl_days=raw.get("ttl_days", default.ttl_days),
        deny_content=tuple(str(s).casefold()
                           for s in raw.get("deny_content", default.deny_content)),
    )
