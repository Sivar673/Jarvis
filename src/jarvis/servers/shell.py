"""The shell MCP server: `shell.run`.

This is the weakest executor in the system and the docstring should say so
before the code does. `fs.read` and `fs.write` are constrained because the
broker resolves their path argument and `safeio` opens exactly that path.
`shell.run` hands a command to another program, and that program's file
access is not visible to the broker at all. `sh -c 'cat ~/.ssh/id_rsa'` never
touches a path check.

So what is actually enforced here, and what is not:

  enforced   confirm tier on every invocation, argv shown in the prompt
  enforced   no shell interpretation — argv is split and exec'd directly, so
             `;`, `|`, `$(...)` and `>` are literal arguments, not operators
  enforced   cwd is a path argument, so it is resolved and root-contained
  enforced   environment is allowlisted, so credentials in the parent's env
             do not reach the child
  enforced   wall-clock timeout, output cap, no stdin
  NOT        which files the command reads or writes
  NOT        network egress, except that `curl` is never-tier by name

The `curl` rule is name matching, and name matching is not containment:
`/usr/bin/curl` matches, `CURL` does not (the rule is case-sensitive), and
`python -c "import urllib..."` was never going to. Treat it as a speed bump
that catches the obvious case, not as an egress control.

The real fix for all of the NOTs is a restricted filesystem view for the
child process — a sandbox profile on macOS, a mount namespace on Linux. That
is Phase 3 work. Until then: **do not put a standing grant on `shell.run`.**
It is the one grant that would hand over everything the rest of the layer
protects.

## Why argv splitting rather than an argv list argument

`command` stays a single string because `policy.toml` matches tiers on
substrings of it (`when = { command = "curl" }`). Taking a list here would
turn that rule into `"curl" in "['curl', 'x']"` — still true by luck for this
case, false for `rm -rf /`, and silently weakened either way. The policy file
and the executor have to agree on the shape of the argument, and the policy
file is the thing users edit.
"""

from __future__ import annotations

import os
import shlex
import subprocess

from jarvis.broker import Broker, Grant
from jarvis.errors import Denied
from jarvis.provenance import Channel
from jarvis.servers.base import ToolServer

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_OUTPUT_BYTES = 100_000

ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER")
"""Allowlist, not a denylist.

A denylist over the parent environment loses the moment someone exports
`ANTHROPIC_API_KEY` or `AWS_SESSION_TOKEN` under a name nobody predicted.
The child gets these and nothing else; a command that needs more is a
deliberate policy change, not an accident.
"""


def _child_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOWLIST if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return env


def build(broker: Broker) -> ToolServer:
    server = ToolServer("shell", broker)

    @server.tool(
        "shell.run",
        channel=Channel.SHELL_OUTPUT,
        path_args=("cwd",),
        writes=True,
        description="Run a command without a shell, inside a declared root.",
        schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout": {"type": "number"},
            },
            "required": ["command", "cwd"],
        },
    )
    def run(grant: Grant) -> str:
        args = grant.consume()
        command = str(args.get("command", ""))
        cwd = grant.facts("cwd").resolved

        argv = shlex.split(command)
        if not argv:
            raise Denied("empty command", rule="shell.empty")

        timeout = min(float(args.get("timeout") or DEFAULT_TIMEOUT_SECONDS),
                      DEFAULT_TIMEOUT_SECONDS)

        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                env=_child_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                shell=False,  # explicit; the whole argument of this module
                check=False,
            )
        except FileNotFoundError:
            raise Denied(f"{argv[0]}: command not found", rule="shell.not_found") from None
        except subprocess.TimeoutExpired:
            raise Denied(
                f"{argv[0]}: exceeded {timeout}s and was killed", rule="shell.timeout"
            ) from None

        out = _cap(completed.stdout)
        err = _cap(completed.stderr)
        parts = [f"exit {completed.returncode}"]
        if out:
            parts.append(out)
        if err:
            parts.append(f"[stderr]\n{err}")
        return "\n".join(parts)

    return server


def _cap(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT_BYTES:
        return text[:MAX_OUTPUT_BYTES] + f"\n…[truncated at {MAX_OUTPUT_BYTES}]"
    return text
