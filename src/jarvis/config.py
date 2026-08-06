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
                if best is None or rule.tier > best:
                    best, best_rule = rule.tier, rule.name
        if best is None:
            return self.default_tier, f"default={self.default_tier.value}"
        return best, best_rule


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

    unknown = set(raw) - {"roots", "audit", "killswitch", "queue", "tools", "deny"}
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
            )
        )

    deny_section = raw.get("deny", {})
    extra_deny = tuple(str(p).casefold() for p in deny_section.get("patterns", []))

    home = Path.home()
    return PolicyConfig(
        roots=roots,
        read_only_roots=read_only,
        deny_patterns=CREDENTIAL_PATTERNS + extra_deny,
        tool_rules=rules,
        audit_path=Path(raw.get("audit", {}).get("path", home / "Jarvis" / "audit.jsonl")).expanduser(),
        killswitch_path=Path(raw.get("killswitch", {}).get("path", home / "Jarvis" / "HALTED")).expanduser(),
        queue_path=Path(raw.get("queue", {}).get("path", home / "Jarvis" / "queue.jsonl")).expanduser(),
        policy_path=path.expanduser().resolve(),
    )
